/* hermes-hq-proactive (Beta): the plugin's page.
 * Uses window.__HERMES_PLUGIN_SDK__ so the same file runs in Hermes Desktop and in the
 * Hermes HQ app (iPhone and Mac) with no build step.
 *
 * How the page is laid out (0.6.0-beta.3):
 *   - A header like a connector's: an icon tile that shows the state, the name, one status
 *     line, and the switch. On a wide page the four tabs sit in the same bar.
 *   - Today is what needs you, first. Open Items reads like a reminders list. History is what
 *     it learned and what it did. Settings saves each change as you make it.
 *   - Anything you add or edit opens in a sheet, never a form that pushes the list down.
 *   - One thing spins at a time: only the control you touched waits for its own answer.
 *
 * [proactivity-080] Inside Hermes HQ (window.__HQ_HOST__ is set) the app's own Settings ›
 * Proactivity (Beta) page holds every setting, so this page keeps the records only: no Settings
 * tab, no on/off switch, no turn-on screen, and one line that says where settings live. In a
 * plain browser everything stays as it was.
 */
(function () {
  "use strict";

  const PLUGIN_NAME = "hermes-hq-proactive";
  const API = "/api/plugins/hermes-hq-proactive";
  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;

  const React = SDK.React;
  const h = React.createElement;
  const HOOKS = SDK.hooks || {};
  const useState = HOOKS.useState;
  const useEffect = HOOKS.useEffect;
  const useCallback = HOOKS.useCallback;
  const useMemo = HOOKS.useMemo;
  const useRef = HOOKS.useRef || React.useRef;
  const C = SDK.components || {};
  const Button = C.Button;
  const Input = C.Input;
  const HostDialog = C.Dialog && C.DialogContent ? C.Dialog : null;
  const HostDialogContent = C.DialogContent || null;
  const HostConfirm = C.ConfirmDialog || null;
  const isoTimeAgo = (SDK.utils || {}).isoTimeAgo;

  const WIN = typeof window !== "undefined" ? window : null;
  const DOC = typeof document !== "undefined" ? document : null;

  // ---- The words the page uses. One name per thing, everywhere. ----------------------------

  const ALL_TABS = [
    ["today", "Today"],
    ["loops", "Open Items"],
    ["history", "History"],
    ["settings", "Settings"],
  ];

  // [proactivity-080] Hermes HQ shows this page with its own settings screen beside it. Asked each
  // time, because the host sets its marker before this script runs but a test may set it later.
  function inHQ() {
    return !!(WIN && WIN.__HQ_HOST__);
  }
  function tabList() {
    return inHQ() ? ALL_TABS.filter(function (entry) { return entry[0] !== "settings"; }) : ALL_TABS;
  }
  const HQ_SETTINGS_LINE = "Change settings in Settings › Proactivity (Beta).";

  // [proactivity-080] The one sentence that says what it is, and the one that says what it reads.
  // [proactivity-080] Word for word the app's ProactivityBeta.featureSentence and .disclosure (’ included).
  const FEATURE_LINE = "Proactivity lets your bot keep an eye on what you’ve left open (replies you owe, deadlines, trips) and tell you in its chat. It only reads; it never sends, books or changes anything for you.";
  const READS_LINE = "It reads this bot’s 1:1 chats, its connected apps (calendar, mail, Slack, Notion) and, on your main bot, your chats with your other bots and their unanswered reports — read-only. It can optionally run read-only command-line tools. What it reads goes only to the model your bot already uses.";
  const SPEAK_UP_OFF = "Keeping track quietly. Nothing is posted until you turn Speak Up back on.";

  const CATEGORIES = {
    next_step: { label: "Next steps", icon: "lightbulb" },
    follow_up: { label: "Follow-ups", icon: "return" },
    pre_event: { label: "Getting ready for something", icon: "calendar" },
    prepared_draft: { label: "Things coming due", icon: "doc" },
    pattern_automation: { label: "Requests you repeat", icon: "repeat" },
    stale_check: { label: "Things gone quiet", icon: "hourglass" },
  };

  const KINDS = {
    waiting_on: { label: "Waiting on someone", short: "Waiting on", icon: "hourglass" },
    follow_up: { label: "To follow up", short: "Follow up", icon: "return" },
    pre_event: { label: "To get ready for", short: "Get ready", icon: "calendar" },
    commitment: { label: "Said I would", short: "Said I would", icon: "person" },
  };

  const CLOSED_BY = {
    user: "you",
    bot: "the bot",
    scan: "a look through your chats, which saw it was done",
    task: "you, by adding it to Tasks",
    idea_dismissed: "you, by dismissing it in Tasks › Ideas",
    offer: "you, by marking its suggestion done",
    not_wanted: "you, by telling the bot you did not want it brought up",
    elapsed: "the date passing",
    aged_out: "the bot, because nobody mentioned it again",
    same_thing: "the bot, because it was on the list twice",
    over_limit: "the bot, to keep the list short",
  };

  // Where a find goes. The value is the setting's; the words are the choice as the page offers it.
  const PLACES = [
    // [proactivity-080] The app's placeChoices words; the page does not know the bot's name.
    ["chat", "In this bot's chat", "Messages you right in chat when something needs you."],
    ["ideas", "Tasks › Ideas", "Saves cards in Tasks › Ideas to review on your own time."],
    ["page", "Only on the Proactivity page", "Nothing is posted in chat: check-ins, heads-ups and nudges all wait on the Proactivity page."],
  ];

  const WATCH_KINDS = {
    deadline: { label: "A date", icon: "calendar", sub: "Tells you as it gets close." },
    file_change: { label: "A file changing", icon: "doc", sub: "Tells you when it is edited." },
    custom_timer: { label: "On repeat", icon: "repeat", sub: "Brings it up again and again." },
  };
  const WATCH_DISPLAY = Object.assign({}, WATCH_KINDS, {
    flight: { label: "Flight", icon: "calendar", sub: "Checks weather, flight status and timing." },
    event_logistics: { label: "Upcoming event", icon: "calendar", sub: "Checks weather, location and details." },
    shipment: { label: "Delivery", icon: "doc", sub: "Watches for delivery updates." },
    reply_watch: { label: "Waiting on a reply", icon: "return", sub: "Watches until a reply arrives." },
  });

  const REMIND = [[0, "On the day"], [24, "1 day before"], [72, "3 days before"], [168, "1 week before"]];
  const CADENCE = [[24, "Every day"], [48, "Every 2 days"], [168, "Every week"], [720, "Every month"]];
  const LATER = [[24, "Tomorrow"], [72, "In 3 days"], [168, "Next week"]];
  const LOOKS = [[0, "Off"], [2, "2h"], [3, "3h"], [4, "4h"]];

  const CLI_PROGRAMS = [["gh", "GitHub"], ["gws", "Google Workspace"], ["spark", "Spark Mail"]];

  const SLOT_LABELS = {
    morning: "Morning check-in",
    midday: "Midday check-in",
    evening: "Night-Before Heads-Up",
    manual: "Check-in you started",
    radar: "Daytime Heads-Up",
  };

  // A scheduled job as a person says it: "Hermes refused the morning timer".
  const JOB_WORDS = { morning: "morning", midday: "midday", evening: "night-before", radar: "daytime heads-up" };

  const OUTCOMES = {
    said: { label: "Posted", dot: "green" },
    all_clear: { label: "Nothing needed you", dot: "green" },
    alerted: { label: "Alerted you", dot: "orange" },
    quiet: { label: "Nothing to say", dot: "hollow" },
    silent: { label: "Nothing to say", dot: "hollow" },
    running: { label: "Running now", dot: "pulse" },
    timed_out: { label: "Did not finish", dot: "hollow" },
  };

  const DECK_ICONS = {
    lightbulb: "lightbulb",
    draft: "pencil",
    compare: "columns",
    research: "magnifier",
    calendar: "calendar",
    followup: "return",
  };

  // One line of activity: which filter it belongs to and the mark it gets.
  const ACTIVITY = {
    loop_captured: { group: "found", icon: "plus", tone: "tint" },
    offer_created: { group: "found", icon: "lightbulb", tone: "tint" },
    sweep_completed: { group: "found", icon: "magnifier", tone: "tint" },
    deck_offered: { group: "found", icon: "lightbulb", tone: "tint" },
    loop_closed_by_scan: { group: "found", icon: "check-circle", tone: "green" },
    loops_tidied: { group: "found", icon: "check-circle", tone: "grey" },
    loop_closed_by_tasks: { group: "found", icon: "check-circle", tone: "green" },
    said_in_chat: { group: "messages", icon: "bubble", tone: "tint" },
    live_radar_alert: { group: "messages", icon: "bubble", tone: "orange" },
    scout_started: { group: "messages", icon: "sunrise", tone: "tint" },
    checkin_started: { group: "messages", icon: "sunrise", tone: "tint" },
    checkin_finished: { group: "messages", icon: "sunrise", tone: "tint" },
    checkin_retry: { group: "messages", icon: "sunrise", tone: "tint" },
    fence_blocked_tool: { group: "stopped", icon: "shield-check", tone: "orange" },
    fence_budget_reached: { group: "other", icon: "clock", tone: "grey" },
    offer_blocked_safety: { group: "stopped", icon: "shield-check", tone: "orange" },
    offer_suppressed: { group: "stopped", icon: "eye-slash", tone: "grey" },
    settings_updated: { group: "settings", icon: "sliders", tone: "grey" },
    calibration_reset: { group: "settings", icon: "sliders", tone: "grey" },
    taste_reset: { group: "settings", icon: "sliders", tone: "grey" },
    taste_chat_feedback: { group: "other", icon: "check", tone: "tint" },
    watch_auto_added: { group: "found", icon: "eye", tone: "tint" },
    offer_answered: { group: "other", icon: "check", tone: "green" },
    offer_closed: { group: "other", icon: "check", tone: "grey" },
    deck_task_started: { group: "other", icon: "play", tone: "green" },
    deck_task_hidden: { group: "other", icon: "eye-slash", tone: "grey" },
    sweep_quiet: { group: "other", icon: "eye", tone: "grey" },
    cli_read: { group: "other", icon: "terminal", tone: "grey" },
  };

  const ACTIVITY_FILTERS = [
    ["all", "All"],
    ["found", "Found"],
    ["messages", "Messages"],
    ["stopped", "Stopped"],
    ["settings", "Settings"],
  ];

  const ACTIVITY_FIRST = 12;

  // What a fresh install is set to. A group of settings that differs from this gets a small dot.
  const DEFAULTS = {
    autonomy_mode: "prep",
    in_turn_enabled: true,
    loop_radar_enabled: true,
    pattern_detection_enabled: false,
    idle_sweep_enabled: true,
    allow_llm_in_sweep: true,
    stale_waiting_days: 3,
    scan_lookback_hours: 72,
    daily_offer_budget: 6,
    daily_interrupt_budget: 2,
    max_context_loops: 3,
    cli_read_enabled: false,
  };

  const PRESETS = [
    {
      id: "light",
      label: "Light",
      sub: "One check-in each morning. Nothing else.",
      patch: { morning_checkin: true, midday_checkin: false, live_radar_hours: 0, evening_lookahead: false },
    },
    {
      id: "standard",
      label: "Standard",
      sub: "Morning, the night before, and urgent heads-ups every 3 hours.",
      patch: { morning_checkin: true, midday_checkin: false, live_radar_hours: 3, evening_lookahead: true },
    },
    {
      id: "attentive",
      label: "Attentive",
      sub: "Morning and midday, and heads-ups every 2 hours.",
      patch: { morning_checkin: true, midday_checkin: true, live_radar_hours: 2, evening_lookahead: true },
    },
  ];

  const WATCH_FOR_STARTERS = ["Replies I owe people", "Anything with a date this week", "Invoices and renewals"];
  const LEAVE_ALONE_STARTERS = ["Family plans", "Passing ideas", "Routine updates"];

  const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

  // ---- Small helpers ------------------------------------------------------------------------

  function cx() {
    const out = [];
    for (let i = 0; i < arguments.length; i += 1) if (arguments[i]) out.push(arguments[i]);
    return out.join(" ");
  }

  function plural(n, one, many) {
    return n + " " + (Number(n) === 1 ? one : many || one + "s");
  }

  function upperFirst(text) {
    const s = String(text || "");
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : "";
  }

  function lowerFirst(text) {
    return /^(Today|Tomorrow)/.test(text) ? text.charAt(0).toLowerCase() + text.slice(1) : text;
  }

  function ago(iso) {
    if (!iso) return "never";
    try {
      return isoTimeAgo ? isoTimeAgo(iso) : iso.slice(0, 16).replace("T", " ");
    } catch (_err) {
      return String(iso).slice(0, 10);
    }
  }

  function validDate(value) {
    const d = value instanceof Date ? value : new Date(value);
    return Number.isNaN(d.getTime()) ? null : d;
  }

  // "Wed, Mar 4" (with the year only when it is not this one).
  function shortDay(value) {
    const d = validDate(value);
    if (!d) return "";
    const words = { weekday: "short", month: "short", day: "numeric" };
    if (d.getFullYear() !== new Date().getFullYear()) words.year = "numeric";
    try {
      return d.toLocaleDateString(undefined, words);
    } catch (_err) {
      return "";
    }
  }

  // "Nov 27".
  function monthDay(value) {
    const d = validDate(value);
    if (!d) return "";
    try {
      return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    } catch (_err) {
      return "";
    }
  }

  // "2026-03-04" read as a day on the calendar, not as a moment in UTC.
  function plainDay(day) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day || ""));
    return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : null;
  }

  function isoDay(d) {
    const pad = function (n) { return String(n).padStart(2, "0"); };
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
  }

  function daysFromToday(n) {
    const now = new Date();
    return new Date(now.getFullYear(), now.getMonth(), now.getDate() + n);
  }

  // Whole calendar days from today to *value* on this device's calendar.
  function dayDistance(value) {
    const d = validDate(value);
    if (!d) return 0;
    const start = function (x) { return new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime(); };
    return Math.round((start(d) - start(new Date())) / 86400000);
  }

  // "08:00" as the person's own clock writes it: "8:00 AM" or "08:00".
  function clockWords(hm) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(hm || "").trim());
    if (!m) return String(hm || "");
    try {
      return new Date(2000, 0, 1, Number(m[1]), Number(m[2])).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
    } catch (_err) {
      return String(hm);
    }
  }

  function timeOfDay(iso) {
    const d = validDate(iso);
    if (!d) return "";
    try {
      return d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
    } catch (_err) {
      return "";
    }
  }

  // "2:00 – 8:00 PM": the first time drops its AM or PM when the second says the same.
  function timeRange(fromIso, toIso) {
    const a = timeOfDay(fromIso);
    const b = timeOfDay(toIso);
    if (!a || !b || a === b) return a || b;
    const tail = /\s?([AP]M)$/i;
    const ta = tail.exec(a);
    const tb = tail.exec(b);
    const first = ta && tb && ta[1].toLowerCase() === tb[1].toLowerCase() ? a.replace(tail, "") : a;
    return first + " – " + b;
  }

  // "Today", "Yesterday", or "Thu, Nov 26": the heading over one day of activity.
  function dayHeading(iso) {
    const d = validDate(iso);
    if (!d) return "";
    const diff = dayDistance(d);
    if (diff === 0) return "Today";
    if (diff === -1) return "Yesterday";
    return shortDay(d);
  }

  function hmParts(text, hh, mm) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(text || "").trim());
    return m ? [Number(m[1]), Number(m[2])] : [hh, mm];
  }

  function minutesOf(text, hh, mm) {
    const parts = hmParts(text, hh, mm);
    return parts[0] * 60 + parts[1];
  }

  function padTime(text) {
    const parts = hmParts(text, 0, 0);
    return String(parts[0]).padStart(2, "0") + ":" + String(parts[1]).padStart(2, "0");
  }

  // Resolves true only when the text really reached the clipboard.
  function copyText(text) {
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
        return navigator.clipboard.writeText(text).then(
          function () { return true; },
          function () { return false; }
        );
      }
    } catch (_err) {
      /* fall through */
    }
    return Promise.resolve(false);
  }

  function errorText(err, fallback) {
    const text = err && err.message ? String(err.message) : "";
    return text && text.length < 200 ? text : fallback;
  }

  // A route this Hermes does not have yet: HQ sets `status`; Hermes Desktop starts its message with it.
  function routeMissing(err) {
    return !!err && (Number(err.status) === 404 || /^(Error:\s*)?404\b/.test(String(err.message || "")));
  }

  // ---- The schedule, in words ---------------------------------------------------------------

  function morningTime(cfg) {
    return cfg.checkin_time || (String(cfg.brief_hour !== undefined ? cfg.brief_hour : 8).padStart(2, "0") + ":00");
  }

  function morningOn(cfg) {
    return cfg.morning_checkin !== undefined ? !!cfg.morning_checkin : !!cfg.daily_brief_enabled;
  }

  function keepsTrackOnly(cfg) {
    return String(cfg.autonomy_mode || "prep") === "observe";
  }

  // The weekday on the Hermes clock, 0 = Sunday. The phone may be in another time zone.
  function hermesWeekday(timezone) {
    try {
      const name = new Date().toLocaleDateString("en-US", { weekday: "long", timeZone: timezone || undefined });
      const idx = WEEKDAYS.indexOf(name);
      if (idx !== -1) return idx;
    } catch (_err) {
      /* fall through */
    }
    return new Date().getDay();
  }

  function eveningOn(cfg) {
    return cfg.evening_lookahead !== false;
  }

  // A check-in or heads-up the settings ask for that Hermes could not put on its timer.
  // [proactivity-080] A Hermes that says which job and why (`schedule_trouble`) is taken at its
  // word; an older one is read from the four job states, the night-before and daytime ones too.
  // `state` is "unavailable" when this Hermes can't run scheduled jobs at all, else "degraded".
  function scheduleTrouble(st) {
    const cfg = st.settings || {};
    if (!st.enabled || keepsTrackOnly(cfg)) return null;
    const told = st.schedule_trouble;
    if (told && typeof told === "object" && told.job) {
      const job = JOB_WORDS[told.job] ? told.job : "morning";
      return {
        state: told.kind === "unsupported" ? "unavailable" : "degraded",
        job: job,
        morning: job === "morning",
        midday: job === "midday",
        message: told.message ? String(told.message) : "",
      };
    }
    const bad = function (state) { return state === "degraded" || state === "unavailable"; };
    const jobs = [
      ["morning", morningOn(cfg), st.brief_job],
      ["midday", !!cfg.midday_checkin, st.midday_job],
      ["evening", eveningOn(cfg), st.evening_job],
      ["radar", Number(cfg.live_radar_hours || 0) > 0 && cfg.scout_tools_enabled !== false, st.radar_job],
    ].filter(function (row) { return row[1] && bad(row[2]); });
    if (jobs.length === 0) return null;
    const first = jobs[0];
    return {
      state: first[2] === "unavailable" ? "unavailable" : "degraded",
      job: first[0],
      morning: jobs.some(function (row) { return row[0] === "morning"; }),
      midday: jobs.some(function (row) { return row[0] === "midday"; }),
      message: "",
    };
  }

  // "Hermes refused the morning timer", or "This Hermes can't run scheduled jobs".
  function troubleWords(trouble) {
    if (!trouble) return "";
    return trouble.state === "unavailable" ? "This Hermes can't run scheduled jobs" : "Hermes refused the " + JOB_WORDS[trouble.job] + " timer";
  }

  function dayName(distance, weekday, date) {
    if (distance === 0) return "Today";
    if (distance === 1) return "Tomorrow";
    if (distance > 1 && distance < 7) return WEEKDAYS[weekday];
    return shortDay(date) || WEEKDAYS[weekday];
  }

  // The next check-in as Hermes reports it: { at: "2026-03-05T08:00-06:00", slot, weekdays_only }.
  // The date and time are read as written, on the Hermes clock, whatever zone this device is in.
  function nextFromStatus(next) {
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(String((next && next.at) || ""));
    if (!m) return null;
    const off = /([+-])(\d{2}):?(\d{2})$/.exec(next.at);
    const offsetMinutes = off
      ? (off[1] === "-" ? -1 : 1) * (Number(off[2]) * 60 + Number(off[3]))
      : /Z$/.test(next.at) ? 0 : -new Date().getTimezoneOffset();
    const hermesNow = new Date(Date.now() + offsetMinutes * 60000);
    const today = Date.UTC(hermesNow.getUTCFullYear(), hermesNow.getUTCMonth(), hermesNow.getUTCDate());
    const then = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    const distance = Math.round((then - today) / 86400000);
    const weekday = new Date(then).getUTCDay();
    const time = clockWords(m[4] + ":" + m[5]);
    const day = dayName(distance, weekday, new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
    return { day: day, time: time, text: day + ", " + time, slot: next.slot || "morning" };
  }

  // The same answer worked out here, for a Hermes whose status does not carry next_checkin yet.
  function nextFromSettings(st) {
    const cfg = st.settings || {};
    if (keepsTrackOnly(cfg)) return null;
    const slots = [];
    if (morningOn(cfg)) slots.push({ time: padTime(morningTime(cfg)), weekdaysOnly: cfg.checkin_days === "weekdays", slot: "morning" });
    if (cfg.midday_checkin) slots.push({ time: padTime(cfg.midday_time || "13:00"), weekdaysOnly: true, slot: "midday" });
    if (slots.length === 0) return null;
    slots.sort(function (a, b) { return a.time < b.time ? -1 : 1; });
    const now = padTime(st.local_time || "00:00");
    const today = hermesWeekday(st.timezone);
    for (let offset = 0; offset < 8; offset += 1) {
      const weekday = (today + offset) % 7;
      for (let i = 0; i < slots.length; i += 1) {
        const slot = slots[i];
        if (slot.weekdaysOnly && (weekday === 0 || weekday === 6)) continue;
        if (offset === 0 && slot.time <= now) continue;
        const day = dayName(offset, weekday, daysFromToday(offset));
        const time = clockWords(slot.time);
        return { day: day, time: time, text: day + ", " + time, slot: slot.slot };
      }
    }
    return null;
  }

  function nextCheckin(st) {
    // With Speak Up off nothing is posted, so there is no next check-in to promise.
    if (!st.enabled || keepsTrackOnly(st.settings || {})) return null;
    if (st.next_checkin === undefined) return nextFromSettings(st);
    return st.next_checkin ? nextFromStatus(st.next_checkin) : null;
  }

  function lastCheckin(overview) {
    const st = overview.status || {};
    if (st.last_checkin !== undefined) return st.last_checkin;
    return (overview.checkins || [])[0] || null;
  }

  // What today's row counts: extra nudges when finds are said in the chat, suggestions otherwise.
  // [proactivity-080] Nudges reset at midnight on the Hermes clock (`messages_*_today`); an older
  // Hermes only has its rolling 24 hours, which it sends under the old names.
  function usageFor(st) {
    const b = st.budgets || {};
    const today = b.messages_limit_today !== undefined;
    if (st.inbox && st.inbox.to_chat && (today || b.messages_limit_24h !== undefined)) {
      return {
        label: "Nudges Today",
        used: Number((today ? b.messages_used_today : b.messages_used_24h) || 0),
        limit: Number((today ? b.messages_limit_today : b.messages_limit_24h) || 0),
      };
    }
    return { label: "Suggestions Today", used: Number(b.offers_used_24h || 0), limit: Number(b.offers_limit_24h || 0) };
  }

  // "until tomorrow" for a moment on the Hermes clock, or "until Friday, 9:00 AM".
  function untilWords(iso) {
    if (iso === "tomorrow") return "until tomorrow";
    const when = nextFromStatus({ at: iso });
    if (!when) return "for now";
    if (when.day === "Tomorrow" && /T00:00/.test(String(iso))) return "until tomorrow";
    return "until " + lowerFirst(when.text);
  }

  // [proactivity-080] "Pause Until Tomorrow": nothing is posted until then, tracking goes on.
  // The setting is read first, since a pick made here shows there before Hermes answers.
  function pausedUntil(st) {
    const cfg = st.settings || {};
    const value = cfg.paused_until !== undefined ? cfg.paused_until : st.paused_until;
    if (!value) return null;
    if (value === "tomorrow") return { at: value, words: "Paused until tomorrow" };
    const d = validDate(value);
    if (!d || d.getTime() <= Date.now()) return null;
    return { at: value, words: "Paused " + untilWords(value) };
  }

  // [proactivity-080] Today's extra nudges are used up, so daytime heads-ups wait until midnight.
  function nudgesPaused(st) {
    const value = st.nudges_paused_until;
    const d = value ? validDate(value) : null;
    return !!d && d.getTime() > Date.now();
  }

  // [proactivity-080] A scheduled check-in that did not run, in words: "This morning's check-in didn't run".
  function missedWords(missed) {
    if (!missed || typeof missed !== "object") return null;
    const slot = JOB_WORDS[missed.slot] && missed.slot !== "radar" ? missed.slot : "morning";
    const name = slot === "evening" ? "night-before heads-up" : JOB_WORDS[slot] + " check-in";
    const day = plainDay(missed.date);
    const distance = day ? dayDistance(day) : 0;
    const title = distance === 0
      ? (slot === "morning" ? "This morning's check-in didn't run" : "Today's " + name + " didn't run")
      : distance === -1
        ? "Yesterday's " + name + " didn't run"
        : "The " + name + " on " + shortDay(day) + " didn't run";
    const why = {
      host_offline: "Hermes was offline at the time.",
      schedule_refused: "Hermes refused its timer.",
    }[missed.reason] || "";
    return { title: title, sub: (why ? why + " " : "") + "Check In Now posts one whenever you like." };
  }

  // [proactivity-080] Where finds really go, when it is not where you picked (no chat to post in,
  // say). Older Hermes calls it `goes_to`.
  function placeNote(st) {
    const inbox = st.inbox || {};
    const where = inbox.where !== undefined ? inbox.where : inbox.goes_to;
    const picked = (st.settings || {}).finds_go_to || "chat";
    return where && where !== picked && inbox.note ? String(inbox.note) : null;
  }

  // The one line under the name, and the look of the tile beside it. First match wins.
  function heroState(overview, checking) {
    const st = overview.status;
    const cfg = st.settings || {};
    if (!st.enabled) {
      return { dot: "hollow", text: "Off · Nothing is read, noted or sent", icon: "sunrise", tone: "muted" };
    }
    // [proactivity-080] The app's order and words (ProactivityBeta.headline): off, schedule trouble,
    // checking in, paused, keeping track quietly, page only, quiet hours, next, heads-ups only, none.
    const next = nextCheckin(st);
    const nextWords = next ? "Next check-in " + lowerFirst(next.text) : "";
    const trouble = scheduleTrouble(st);
    if (trouble) {
      return { dot: "orange", text: troubleWords(trouble), icon: "warning", tone: "orange", details: true };
    }
    const last = lastCheckin(overview);
    if (last && last.outcome === "running") {
      return { dot: "pulse", text: "Checking in now…", icon: "sunrise", tone: "tint" };
    }
    if (checking) {
      return { dot: "pulse", text: "Scanning recent chats…", icon: "sunrise", tone: "tint" };
    }
    const paused = pausedUntil(st);
    if (paused) {
      return { dot: "hollow", text: paused.words, icon: "moon", tone: "ink", resume: true };
    }
    if (keepsTrackOnly(cfg)) return { dot: "green", text: "On · Keeping track quietly", icon: "sunrise", tone: "tint" };
    if (String(cfg.finds_go_to || "chat") === "page") {
      return { dot: "green", text: "On · Only on the Proactivity page", icon: "sunrise", tone: "tint" };
    }
    if (st.quiet_hours_active) {
      return {
        dot: "hollow",
        text: "Quiet until " + clockWords(cfg.quiet_end) + (nextWords ? " · " + nextWords : ""),
        icon: "moon",
        tone: "ink",
      };
    }
    if (next) return { dot: "green", text: "On · " + nextWords, icon: "sunrise", tone: "tint" };
    if (headsUpsOnly(cfg)) return { dot: "green", text: "On · Heads-ups only", icon: "sunrise", tone: "tint" };
    return { dot: "orange", text: "On · No check-in scheduled", icon: "sunrise", tone: "tint" };
  }

  // No check-in is on, but the night-before or daytime heads-ups are: a choice, not a fault.
  function headsUpsOnly(cfg) {
    if (morningOn(cfg) || cfg.midday_checkin === true) return false;
    const looks = Number(cfg.live_radar_hours || 0) > 0 && cfg.scout_tools_enabled !== false;
    return cfg.evening_lookahead !== false || looks;
  }

  // "Checked: read 4 new messages…" reads better after "Chats scanned 7m ago" without its first word.
  function lookWords(summary) {
    return upperFirst(String(summary || "").replace(/^Checked:\s*/i, ""));
  }

  function lookLine(result) {
    if (!result) return "Finished scanning chats.";
    if (result.ran === false) return result.reason || "It did not scan chats this time.";
    return lookWords(result.summary) || "Finished scanning chats.";
  }

  // The hours a daytime look runs at, worked out the way Hermes schedules them.
  function lookHours(cfg) {
    const interval = Number(cfg.live_radar_hours || 0);
    if ([2, 3, 4].indexOf(interval) === -1 || cfg.scout_tools_enabled === false) return [];
    const qs = hmParts(cfg.quiet_start, 22, 0);
    const qe = hmParts(cfg.quiet_end, 8, 0);
    const wake = (qe[0] + (qe[1] > 0 ? 1 : 0)) % 24;
    let waking = [];
    for (let hour = 0; hour < 24; hour += 1) {
      if (qs[0] === qe[0]) {
        if (hour >= 8 && hour < 22) waking.push(hour);
      } else if (wake < qs[0]) {
        if (hour >= wake && hour < qs[0]) waking.push(hour);
      } else if (hour >= wake || hour < qs[0]) {
        waking.push(hour);
      }
    }
    if (waking.length === 0) for (let hour = 9; hour < 21; hour += 1) waking.push(hour);
    const morning = morningOn(cfg);
    const morningHour = hmParts(morningTime(cfg), 8, 0)[0];
    const middayHour = hmParts(cfg.midday_time || "13:00", 13, 0)[0];
    const start = morning ? (morningHour + interval) % 24 : waking[0];
    let hours = [];
    const at = waking.indexOf(start);
    if (at !== -1) {
      for (let i = at; i < waking.length; i += interval) hours.push(waking[i]);
    } else {
      waking.forEach(function (hour) {
        if (morning && hour === morningHour) return;
        const gap = hours.length ? (((hour - hours[hours.length - 1]) % 24) + 24) % 24 : interval;
        if (gap >= interval) hours.push(hour);
      });
    }
    if (morning) hours = hours.filter(function (hour) { return hour !== morningHour; });
    if (cfg.midday_checkin) {
      const apart = hours.filter(function (hour) { return Math.abs(hour - middayHour) > 1; });
      if (apart.length) hours = apart;
    }
    if (hours.length === 0) {
      const rest = waking.filter(function (hour) { return !(morning && hour === morningHour); });
      const from = rest.length ? rest : waking;
      hours = [from[Math.floor(from.length / 2)]];
    }
    return hours.filter(function (hour, i) { return hours.indexOf(hour) === i; }).sort(function (a, b) { return a - b; });
  }

  function inQuietHours(minutes, cfg) {
    const start = minutesOf(cfg.quiet_start, 22, 0);
    const end = minutesOf(cfg.quiet_end, 8, 0);
    if (start === end) return false;
    return start < end ? minutes >= start && minutes < end : minutes >= start || minutes < end;
  }

  // ---- Icons: one drawn set, 20 by 20, a 1.6 line in the text's own colour ------------------

  const ICONS = {
    sunrise: ["M3 14.5h14", "M6.2 14.5a3.8 3.8 0 0 1 7.6 0", "M10 5.2v2.3", "M4.6 9.1l1.6 1.6", "M15.4 9.1l-1.6 1.6", "M7.5 17h5"],
    sun: [
      { c: [10, 10, 3.1] }, "M10 3v1.8", "M10 15.2V17", "M3 10h1.8", "M15.2 10H17",
      "M5.05 5.05l1.3 1.3", "M13.65 13.65l1.3 1.3", "M5.05 14.95l1.3-1.3", "M13.65 6.35l1.3-1.3",
    ],
    radar: [
      { c: [10, 10, 1.3], fill: true }, "M6.9 6.9a4.4 4.4 0 0 0 0 6.2", "M13.1 6.9a4.4 4.4 0 0 1 0 6.2",
      "M4.4 4.4a7.9 7.9 0 0 0 0 11.2", "M15.6 4.4a7.9 7.9 0 0 1 0 11.2",
    ],
    moon: ["M16.4 11.7A6.7 6.7 0 1 1 8.3 3.6a5.2 5.2 0 0 0 8.1 8.1z"],
    bubble: ["M5.5 4h9A1.5 1.5 0 0 1 16 5.5v6a1.5 1.5 0 0 1-1.5 1.5H9.6L6 16v-3h-.5A1.5 1.5 0 0 1 4 11.5v-6A1.5 1.5 0 0 1 5.5 4z"],
    lightbulb: ["M7.6 13.4a4.8 4.8 0 1 1 4.8 0v1.3H7.6z", "M8.3 17h3.4"],
    magnifier: [{ c: [9, 9, 4.8] }, "M12.6 12.6l3.9 3.9"],
    check: ["M4.5 10.5l3.5 3.5 7.5-8"],
    "check-circle": [{ c: [10, 10, 7] }, "M6.8 10.2l2.2 2.3 4.2-4.6"],
    "shield-check": ["M10 2.8l5.5 2v4.6c0 3.4-2.3 6.3-5.5 7.6-3.2-1.3-5.5-4.2-5.5-7.6V4.8z", "M7.5 9.9l1.8 1.9 3.3-3.6"],
    calendar: [{ r: [3.5, 4.5, 13, 12, 2] }, "M3.5 8.5h13", "M7 3v3", "M13 3v3"],
    doc: ["M6 3h5.5L15 6.5V16a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z", "M11.5 3v3.5H15", "M7.5 10.5h5", "M7.5 13.5h5"],
    repeat: ["M5 8.5V8a2.5 2.5 0 0 1 2.5-2.5h7", "M12.5 3.5l2 2-2 2", "M15 11.5v.5a2.5 2.5 0 0 1-2.5 2.5h-7", "M7.5 16.5l-2-2 2-2"],
    hourglass: ["M6 3h8", "M6 17h8", "M6.8 3c0 3.3 1.3 4.7 3.2 7-1.9 2.3-3.2 3.7-3.2 7", "M13.2 3c0 3.3-1.3 4.7-3.2 7 1.9 2.3 3.2 3.7 3.2 7"],
    return: ["M8 6.5L4.5 10 8 13.5", "M4.5 10H12a3.5 3.5 0 0 1 3.5 3.5V15"],
    person: [{ c: [10, 7, 3] }, "M4 16.5c.6-3 3-4.5 6-4.5s5.4 1.5 6 4.5"],
    play: ["M7 4.8v10.4a.6.6 0 0 0 .9.5l8.2-5.2a.6.6 0 0 0 0-1L7.9 4.3a.6.6 0 0 0-.9.5z"],
    eye: ["M2.5 10S5.3 5 10 5s7.5 5 7.5 5-2.8 5-7.5 5-7.5-5-7.5-5z", { c: [10, 10, 2.2] }],
    "eye-slash": ["M2.5 10S5.3 5 10 5s7.5 5 7.5 5-2.8 5-7.5 5-7.5-5-7.5-5z", { c: [10, 10, 2.2] }, "M4.5 3.5l11 13"],
    ellipsis: [{ c: [4.5, 10, 1.3], fill: true }, { c: [10, 10, 1.3], fill: true }, { c: [15.5, 10, 1.3], fill: true }],
    plus: ["M10 4.5v11", "M4.5 10h11"],
    minus: ["M4.5 10h11"],
    chevron: ["M7.5 4.5L13 10l-5.5 5.5"],
    "chevron-down": ["M4.5 7.5L10 13l5.5-5.5"],
    x: ["M5 5l10 10", "M15 5L5 15"],
    copy: [{ r: [7, 7, 9.5, 9.5, 1.8] }, "M13 7V5.3a1.8 1.8 0 0 0-1.8-1.8H5.3a1.8 1.8 0 0 0-1.8 1.8v5.9A1.8 1.8 0 0 0 5.3 13H7"],
    sliders: ["M3.5 6h6", "M13.5 6h3", { c: [11.5, 6, 2] }, "M3.5 14h3", "M10.5 14h6", { c: [8.5, 14, 2] }],
    "thumb-up": ["M7 9l3-5.5a1.8 1.8 0 0 1 1.8 1.8V8H15a1.5 1.5 0 0 1 1.5 1.8l-1 5A1.5 1.5 0 0 1 14 16H7z", "M7 9H4.5v7H7"],
    "thumb-down": ["M13 11l-3 5.5a1.8 1.8 0 0 1-1.8-1.8V12H5a1.5 1.5 0 0 1-1.5-1.8l1-5A1.5 1.5 0 0 1 6 4h7z", "M13 11h2.5V4H13"],
    clock: [{ c: [10, 10, 7] }, "M10 6v4.2l2.8 1.8"],
    warning: ["M10 3.6l6.8 12.1H3.2z", "M10 8.6v3.3", "M10 14.1v.1"],
    list: ["M8 5.5h8.5", "M8 10h8.5", "M8 14.5h8.5", { c: [4.4, 5.5, 0.9], fill: true }, { c: [4.4, 10, 0.9], fill: true }, { c: [4.4, 14.5, 0.9], fill: true }],
    pencil: ["M4 16l.8-3.4 8.8-8.8a1.4 1.4 0 0 1 2 0l.6.6a1.4 1.4 0 0 1 0 2L7.4 15.2z", "M12.3 5.1l2.6 2.6"],
    columns: [{ r: [3.5, 4.5, 5.5, 11, 1.4] }, { r: [11, 4.5, 5.5, 11, 1.4] }],
    terminal: [{ r: [3, 4.5, 14, 11, 2] }, "M6.5 8.2l2.3 1.8-2.3 1.8", "M10.5 12h3"],
    gauge: ["M4 14.5a7 7 0 1 1 12 0", "M10 12.5l3-4"],
    apps: [{ r: [3.5, 3.5, 5.5, 5.5, 1.4] }, { r: [11, 3.5, 5.5, 5.5, 1.4] }, { r: [3.5, 11, 5.5, 5.5, 1.4] }, { r: [11, 11, 5.5, 5.5, 1.4] }],
    slash: [{ c: [10, 10, 7] }, "M5.2 14.8l9.6-9.6"],
  };

  function Icon({ name, size, className }) {
    const shapes = ICONS[name] || ICONS.lightbulb;
    const px = size || 20;
    return h(
      "svg",
      {
        className: cx("hq-pro-icon", className),
        viewBox: "0 0 20 20",
        width: px,
        height: px,
        "aria-hidden": "true",
        focusable: "false",
      },
      shapes.map(function (shape, idx) {
        if (typeof shape === "string") return h("path", { key: idx, d: shape });
        const fill = shape.fill ? "is-fill" : undefined;
        if (shape.c) return h("circle", { key: idx, className: fill, cx: shape.c[0], cy: shape.c[1], r: shape.c[2] });
        return h("rect", { key: idx, className: fill, x: shape.r[0], y: shape.r[1], width: shape.r[2], height: shape.r[3], rx: shape.r[4] });
      })
    );
  }

  function Spinner({ size }) {
    const px = size || 16;
    return h(
      "svg",
      { className: "hq-pro-spinner", viewBox: "0 0 20 20", width: px, height: px, "aria-hidden": "true", focusable: "false" },
      h("circle", { cx: 10, cy: 10, r: 7 })
    );
  }

  // A rounded tile with one icon on a soft wash of its own colour.
  function Tile({ icon, tone, size, busy }) {
    const px = size || 28;
    return h(
      "span",
      { className: cx("hq-pro-tile", "is-" + (tone || "tint"), "is-s" + px), "aria-hidden": "true" },
      busy ? h(Spinner, { size: Math.round(px * 0.5) }) : h(Icon, { name: icon, size: Math.round(px * 0.56) })
    );
  }

  function Dot({ tone }) {
    return h("span", { className: cx("hq-pro-dot", "is-" + (tone || "hollow")), "aria-hidden": "true" });
  }

  // ---- Controls every tab is built from -----------------------------------------------------

  // The host's button, with an icon in front and a spinner in its place while its own request runs.
  function Btn({ kind, size, icon, trail, busy, wide, className, disabled, onClick, type, label, menu, expanded, children }) {
    const props = {
      type: type || "button",
      className: cx("hq-pro-btn", kind ? "is-" + kind : "is-primary", size === "md" && "is-md", wide && "is-wide", className),
      disabled: !!disabled || !!busy,
      onClick: onClick,
    };
    if (size !== "md") props.size = "sm";
    if (kind === "soft" || kind === "outline") props.outlined = true;
    if (kind === "ghost") props.ghost = true;
    if (kind === "danger") {
      props.outlined = true;
      props.destructive = true;
    }
    if (busy) props["aria-busy"] = "true";
    if (label) props["aria-label"] = label;
    if (menu) props["aria-haspopup"] = "menu";
    if (expanded !== undefined) props["aria-expanded"] = !!expanded;
    return h(
      Button,
      props,
      busy ? h(Spinner, { size: 15 }) : icon ? h(Icon, { name: icon, size: 16 }) : null,
      children !== undefined && children !== null ? h("span", { className: "hq-pro-btn-label" }, children) : null,
      trail ? h(Icon, { name: trail, size: 12, className: "hq-pro-btn-trail" }) : null
    );
  }

  function IconBtn({ icon, label, onClick, busy, disabled, className, expanded, menu }) {
    const props = {
      type: "button",
      className: cx("hq-pro-iconbtn", className),
      "aria-label": label,
      title: label,
      disabled: !!disabled || !!busy,
      onClick: onClick,
    };
    if (menu) props["aria-haspopup"] = "menu";
    if (expanded !== undefined) props["aria-expanded"] = !!expanded;
    return h("button", props, busy ? h(Spinner, { size: 16 }) : h(Icon, { name: icon, size: 18 }));
  }

  // A switch that reads and moves like the system's.
  function Switch({ checked, disabled, busy, label, onChange }) {
    return h(
      "button",
      {
        type: "button",
        role: "switch",
        "aria-checked": !!checked,
        "aria-label": label,
        "aria-busy": busy ? "true" : undefined,
        disabled: !!disabled || !!busy,
        className: cx("hq-pro-switch", checked && "is-on", busy && "is-busy"),
        onClick: function () { onChange(!checked); },
      },
      h("span", { className: "hq-pro-thumb" })
    );
  }

  function radioKeyNav(options, value, onChange) {
    return function (e) {
      if (e.key !== "ArrowRight" && e.key !== "ArrowDown" && e.key !== "ArrowLeft" && e.key !== "ArrowUp") return;
      e.preventDefault();
      const idx = options.findIndex(function (opt) { return String(opt[0]) === String(value); });
      const dir = e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : -1;
      const nextIdx = (Math.max(0, idx) + dir + options.length) % options.length;
      onChange(options[nextIdx][0]);
      const btns = e.currentTarget && e.currentTarget.querySelectorAll ? e.currentTarget.querySelectorAll('[role="radio"]') : null;
      if (btns && btns[nextIdx] && btns[nextIdx].focus) btns[nextIdx].focus();
    };
  }

  // Pills where one is picked: a list's filter, how often to look, when to be reminded.
  function Chips({ label, options, value, onChange, className, small }) {
    const anySelected = options.some(function (opt) { return String(value) === String(opt[0]); });
    return h(
      "div",
      {
        className: cx("hq-pro-chips", small && "is-small", className),
        role: "radiogroup",
        "aria-label": label,
        onKeyDown: radioKeyNav(options, value, onChange),
      },
      options.map(function (opt, idx) {
        const active = String(value) === String(opt[0]);
        return h(
          "button",
          {
            key: String(opt[0]),
            type: "button",
            role: "radio",
            tabIndex: active || (!anySelected && idx === 0) ? 0 : -1,
            "aria-checked": active,
            className: cx("hq-pro-chip", active && "is-on"),
            onClick: function () { onChange(opt[0]); },
          },
          opt[3] ? h(Icon, { name: opt[3], size: 15 }) : null,
          h("span", { className: "hq-pro-chip-label" }, opt[1]),
          opt[2] !== undefined && opt[2] !== null ? h("span", { className: "hq-pro-chip-count" }, String(opt[2])) : null
        );
      })
    );
  }

  // Two or three short choices side by side, one picked.
  function Seg({ label, options, value, onChange }) {
    return h(
      "div",
      {
        className: "hq-pro-seg",
        role: "radiogroup",
        "aria-label": label,
        onKeyDown: radioKeyNav(options, value, onChange),
      },
      options.map(function (opt, idx) {
        const active = value === opt[0];
        return h(
          "button",
          {
            key: opt[0],
            type: "button",
            role: "radio",
            tabIndex: active || (!value && idx === 0) ? 0 : -1,
            "aria-checked": active,
            className: cx("hq-pro-seg-item", active && "is-on"),
            onClick: function () { onChange(opt[0]); },
          },
          opt[1]
        );
      })
    );
  }

  // A short list of choices at the end of a row. The same on WebKit, Catalyst and Chrome.
  function Pick({ value, options, onChange, label }) {
    return h(
      "span",
      { className: "hq-pro-pick" },
      h(
        "select",
        { value: String(value), "aria-label": label, onChange: function (e) { onChange(e.target.value); } },
        options.map(function (opt) {
          return h("option", { key: opt[0], value: opt[0] }, opt[1]);
        })
      ),
      h(Icon, { name: "chevron-down", size: 12 })
    );
  }

  // A time, picked from every half hour. A saved time off that grid stays in the list.
  function timeOptions(value) {
    const out = [];
    for (let minutes = 0; minutes < 1440; minutes += 30) {
      out.push(String(Math.floor(minutes / 60)).padStart(2, "0") + ":" + String(minutes % 60).padStart(2, "0"));
    }
    const current = padTime(value);
    if (out.indexOf(current) === -1) {
      out.push(current);
      out.sort();
    }
    return out.map(function (t) { return [t, clockWords(t)]; });
  }

  function TimePick({ value, label, onChange }) {
    return h(Pick, { value: padTime(value), label: label, options: timeOptions(value), onChange: onChange });
  }

  // A number you nudge: [ − 3 + ]. It cannot be emptied or typed past its limits.
  function Stepper({ value, min, max, label, zeroWord, onChange }) {
    const parsed = Number(value);
    const current = Number.isNaN(parsed) ? min : Math.max(min, Math.min(max, Math.round(parsed)));
    const set = function (next) {
      const clamped = Math.max(min, Math.min(max, next));
      if (clamped !== current) onChange(clamped);
    };
    const words = current === 0 && zeroWord ? zeroWord : String(current);
    return h(
      "div",
      { className: "hq-pro-stepper", role: "group", "aria-label": label },
      h(
        "button",
        { type: "button", className: "hq-pro-step", "aria-label": "Fewer: " + label, disabled: current <= min, onClick: function () { set(current - 1); } },
        h(Icon, { name: "minus", size: 14 })
      ),
      h(
        "span",
        {
          className: "hq-pro-step-value",
          role: "spinbutton",
          tabIndex: 0,
          "aria-label": label,
          "aria-valuenow": current,
          "aria-valuemin": min,
          "aria-valuemax": max,
          "aria-valuetext": words,
          "aria-live": "polite",
          onKeyDown: function (e) {
            if (e.key === "ArrowUp" || e.key === "ArrowRight") { e.preventDefault(); set(current + 1); }
            else if (e.key === "ArrowDown" || e.key === "ArrowLeft") { e.preventDefault(); set(current - 1); }
            else if (e.key === "Home") { e.preventDefault(); set(min); }
            else if (e.key === "End") { e.preventDefault(); set(max); }
          },
        },
        words
      ),
      h(
        "button",
        { type: "button", className: "hq-pro-step", "aria-label": "More: " + label, disabled: current >= max, onClick: function () { set(current + 1); } },
        h(Icon, { name: "plus", size: 14 })
      )
    );
  }

  // A titled group: a small heading, what it holds, and an optional quiet line under it.
  function Group({ title, count, action, saved, foot, className, children }) {
    return h(
      "section",
      { className: cx("hq-pro-group", className) },
      title || action
        ? h(
            "div",
            { className: "hq-pro-group-head" },
            h(
              "h2",
              { className: "hq-pro-group-title" },
              title,
              count !== undefined && count !== null ? h("span", { className: "hq-pro-count" }, String(count)) : null
            ),
            saved ? h("span", { className: "hq-pro-saved", role: "status" }, h(Icon, { name: "check", size: 12 }), "Saved") : null,
            action || null
          )
        : null,
      children,
      foot ? h("p", { className: "hq-pro-foot" }, foot) : null
    );
  }

  function CardBox({ className, children }) {
    return h("div", { className: cx("hq-pro-card", className) }, children);
  }

  // A fact or a setting: an optional tile, words, and a value or a control at the end.
  function Row({ icon, tone, title, sub, children, below, className }) {
    return h(
      "div",
      { className: cx("hq-pro-row", icon && "has-tile", className) },
      icon ? h(Tile, { icon: icon, tone: tone || "tint", size: 28 }) : null,
      h(
        "div",
        { className: "hq-pro-row-body" },
        h(
          "div",
          { className: "hq-pro-row-line" },
          h(
            "div",
            { className: "hq-pro-row-copy" },
            h("div", { className: "hq-pro-row-title" }, title),
            sub ? h("div", { className: "hq-pro-row-sub" }, sub) : null
          ),
          children !== undefined && children !== null ? h("div", { className: "hq-pro-row-ctl" }, children) : null
        ),
        below ? h("div", { className: "hq-pro-row-below" }, below) : null
      )
    );
  }

  // One of a few choices, each on its own row; the picked one carries a tick.
  function RadioRows({ label, options, value, onChange, under }) {
    const rows = [];
    options.forEach(function (opt) {
      const active = value === opt[0];
      rows.push(
        h(
          "button",
          {
            key: opt[0],
            type: "button",
            role: "radio",
            "aria-checked": active,
            className: cx("hq-pro-radio", active && "is-on"),
            onClick: function () { if (!active) onChange(opt[0]); },
          },
          h(
            "span",
            { className: "hq-pro-row-copy" },
            h("span", { className: "hq-pro-row-title" }, opt[1]),
            opt[2] ? h("span", { className: "hq-pro-row-sub" }, opt[2]) : null
          ),
          h("span", { className: "hq-pro-radio-mark" }, active ? h(Icon, { name: "check", size: 18 }) : null)
        )
      );
      // What belongs to the picked choice sits right under it.
      if (active && under && under[opt[0]]) {
        rows.push(h("div", { key: opt[0] + ":under", className: "hq-pro-radio-under" }, under[opt[0]]));
      }
    });
    return h("div", { className: "hq-pro-radios", role: "radiogroup", "aria-label": label }, rows);
  }

  // A row that opens something: a sheet, or the rows folded under it.
  function Disclose({ icon, tone, title, count, sub, open, onClick, busy, dot }) {
    return h(
      "button",
      {
        type: "button",
        className: cx("hq-pro-disclose", icon && "has-tile"),
        "aria-expanded": open === undefined ? undefined : !!open,
        disabled: !!busy,
        onClick: onClick,
      },
      icon ? h(Tile, { icon: icon, tone: tone || "grey", size: 28, busy: busy }) : null,
      h(
        "span",
        { className: "hq-pro-row-copy" },
        h(
          "span",
          { className: "hq-pro-row-title" },
          title,
          count !== undefined && count !== null ? h("span", { className: "hq-pro-count" }, String(count)) : null,
          dot ? h("span", { className: "hq-pro-changed", title: "Changed from the usual" }) : null
        ),
        sub ? h("span", { className: "hq-pro-row-sub" }, sub) : null
      ),
      h(Icon, { name: "chevron", size: 14, className: cx("hq-pro-chevron", open && "is-open") })
    );
  }

  function Empty({ icon, title, sub }) {
    return h(
      "div",
      { className: "hq-pro-empty" },
      icon ? h(Tile, { icon: icon, tone: "green", size: 38 }) : null,
      h("p", { className: "hq-pro-empty-title" }, title),
      sub ? h("p", { className: "hq-pro-empty-sub" }, sub) : null
    );
  }

  // A draft in a quiet well, with a copy button in its corner.
  function DraftWell({ text, onCopied, tall }) {
    return h(
      "div",
      { className: cx("hq-pro-well", tall && "is-tall") },
      h("div", { className: "hq-pro-well-text" }, text),
      h(IconBtn, {
        icon: "copy",
        label: "Copy",
        className: "hq-pro-well-copy",
        onClick: function () { copyText(text).then(onCopied); },
      })
    );
  }

  // The green line that says what it will never do.
  function Guarantee({ title, text }) {
    return h(
      "div",
      { className: "hq-pro-guarantee" },
      h(Icon, { name: "shield-check", size: 20 }),
      h(
        "div",
        { className: "hq-pro-row-copy" },
        h("div", { className: "hq-pro-guarantee-title" }, title),
        h("div", { className: "hq-pro-row-sub" }, text)
      )
    );
  }

  // ---- Sheets, menus and the bar at the bottom ----------------------------------------------

  function focusables(root) {
    if (!root || !root.querySelectorAll) return [];
    return Array.prototype.slice.call(
      root.querySelectorAll("button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex='0']")
    );
  }

  // A sheet: from the bottom on a phone, a centred panel on anything wider. The host's own dialog
  // when it has one; otherwise the same thing built here.
  function Sheet({ title, onClose, footer, focusFirst, children }) {
    const bodyRef = useRef(null);

    useEffect(function () {
      const body = bodyRef.current;
      if (body) {
        const target = focusFirst && body.querySelector ? body.querySelector("input, textarea, select") : null;
        try {
          (target || body).focus();
        } catch (_err) {
          /* nothing to focus */
        }
      }
      const undo = [];
      if (DOC && !HostDialog) {
        const onKey = function (e) { if (e.key === "Escape") onClose(); };
        DOC.addEventListener("keydown", onKey);
        undo.push(function () { DOC.removeEventListener("keydown", onKey); });
        if (DOC.body && DOC.body.style) {
          const before = DOC.body.style.overflow;
          DOC.body.style.overflow = "hidden";
          undo.push(function () { DOC.body.style.overflow = before; });
        }
      }
      // Keep the sheet above the on-screen keyboard.
      const view = WIN && WIN.visualViewport;
      if (view && view.addEventListener && DOC && DOC.documentElement) {
        const fit = function () {
          const covered = Math.max(0, (WIN.innerHeight || 0) - view.height - view.offsetTop);
          DOC.documentElement.style.setProperty("--hq-pro-kb", Math.round(covered) + "px");
        };
        view.addEventListener("resize", fit);
        view.addEventListener("scroll", fit);
        fit();
        undo.push(function () {
          view.removeEventListener("resize", fit);
          view.removeEventListener("scroll", fit);
          DOC.documentElement.style.removeProperty("--hq-pro-kb");
        });
      }
      return function () { undo.forEach(function (fn) { fn(); }); };
    }, []);

    const body = h(
      "div",
      { ref: bodyRef, className: "hq-pro-sheet-body hq-pro-scope", tabIndex: -1 },
      h("div", { className: "hq-pro-grabber", "aria-hidden": "true" }),
      h(
        "div",
        { className: "hq-pro-sheet-head" },
        h("h2", { className: "hq-pro-sheet-title" }, title),
        h(IconBtn, { icon: "x", label: "Close", className: "hq-pro-sheet-x", onClick: onClose })
      ),
      h("div", { className: "hq-pro-sheet-content" }, children),
      footer ? h("div", { className: "hq-pro-sheet-foot" }, footer) : null
    );

    if (HostDialog) {
      return h(
        HostDialog,
        { open: true, onOpenChange: function (open) { if (!open) onClose(); } },
        h(HostDialogContent, { className: "hq-pro-sheet-host", showCloseButton: false, role: "group", "aria-label": title }, body)
      );
    }
    return h(
      "div",
      {
        className: "hq-pro-sheet-overlay hq-pro-scope",
        onMouseDown: function (e) { if (e.target === e.currentTarget) onClose(); },
      },
      h(
        "div",
        {
          className: "hq-pro-sheet",
          role: "dialog",
          "aria-modal": "true",
          "aria-label": title,
          onKeyDown: function (e) {
            if (e.key !== "Tab") return;
            const items = focusables(e.currentTarget);
            if (items.length === 0) return;
            const first = items[0];
            const last = items[items.length - 1];
            if (e.shiftKey && DOC.activeElement === first) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && DOC.activeElement === last) { e.preventDefault(); first.focus(); }
          },
        },
        body
      )
    );
  }

  // A yes-or-no question. The host's own when it has one.
  function Confirm({ title, description, confirmLabel, destructive, busy, onConfirm, onCancel }) {
    if (HostConfirm) {
      return h(HostConfirm, {
        open: true,
        title: title,
        description: description,
        confirmLabel: confirmLabel,
        cancelLabel: "Cancel",
        destructive: !!destructive,
        loading: !!busy,
        onConfirm: onConfirm,
        onCancel: onCancel,
      });
    }
    return h(
      Sheet,
      {
        title: title,
        onClose: onCancel,
        footer: [
          h(Btn, { key: "no", kind: "soft", size: "md", onClick: onCancel }, "Cancel"),
          h(Btn, { key: "yes", kind: destructive ? "danger" : "primary", size: "md", busy: busy, onClick: onConfirm }, confirmLabel),
        ],
      },
      h("p", { className: "hq-pro-text" }, description)
    );
  }

  // A small menu under the button that opened it. Drawn at the top of the page so no card clips it.
  function MenuLayer({ menu, onClose }) {
    const ref = useRef(null);
    useEffect(function () {
      const items = focusables(ref.current);
      if (items[0]) {
        try { items[0].focus(); } catch (_err) { /* nothing to focus */ }
      }
      if (!DOC) return undefined;
      const onKey = function (e) { if (e.key === "Escape") onClose(); };
      DOC.addEventListener("keydown", onKey);
      const onMove = function () { onClose(); };
      if (WIN && WIN.addEventListener) {
        WIN.addEventListener("resize", onMove);
        WIN.addEventListener("scroll", onMove, { capture: true, passive: true });
      }
      return function () {
        DOC.removeEventListener("keydown", onKey);
        if (WIN && WIN.removeEventListener) {
          WIN.removeEventListener("resize", onMove);
          WIN.removeEventListener("scroll", onMove, { capture: true });
        }
      };
    }, []);
    return h(
      "div",
      { className: "hq-pro-menu-layer hq-pro-scope", onMouseDown: function (e) { if (e.target === e.currentTarget) onClose(); } },
      h(
        "div",
        {
          ref: ref,
          className: "hq-pro-menu",
          role: "menu",
          "aria-label": menu.label,
          style: menu.style,
          onBlur: function (e) {
            const next = e && e.relatedTarget;
            if (next && ref.current && ref.current.contains && !ref.current.contains(next)) onClose();
          },
          onKeyDown: function (e) {
            if (e.key === "Tab") {
              onClose();
              return;
            }
            if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
            e.preventDefault();
            const items = focusables(e.currentTarget);
            const at = items.indexOf(DOC ? DOC.activeElement : null);
            const next = items[(at + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length];
            if (next) next.focus();
          },
        },
        menu.items.map(function (item, idx) {
          return h(
            "button",
            {
              key: idx,
              type: "button",
              role: "menuitem",
              className: cx("hq-pro-menu-item", item.destructive && "is-danger"),
              onClick: function () {
                onClose();
                item.onSelect();
              },
            },
            item.icon ? h(Icon, { name: item.icon, size: 17 }) : null,
            h("span", null, item.label)
          );
        })
      )
    );
  }

  // The bar at the bottom: what just happened, and Undo when it can be taken back.
  function Snackbar({ snack, onUndo, onAction, onHold }) {
    const isError = snack.tone === "error";
    return h(
      "div",
      {
        className: cx("hq-pro-snack hq-pro-scope", isError && "is-error"),
        role: isError ? "alert" : "status",
        "aria-live": isError ? "assertive" : "polite",
        onMouseEnter: function () { if (onHold) onHold(true); },
        onMouseLeave: function () { if (onHold) onHold(false); },
        onFocus: function () { if (onHold) onHold(true); },
        onBlur: function () { if (onHold) onHold(false); },
      },
      h("span", { className: "hq-pro-snack-text" }, snack.message),
      snack.undo ? h("button", { type: "button", className: "hq-pro-snack-undo", onClick: onUndo }, "Undo") : null,
      snack.action ? h("button", { type: "button", className: "hq-pro-snack-undo", onClick: onAction }, snack.action.label) : null
    );
  }

  // ---- Loading, and when it cannot load -----------------------------------------------------

  function SkeletonRows({ rows }) {
    const out = [];
    for (let i = 0; i < rows; i += 1) {
      out.push(
        h(
          "div",
          { key: i, className: "hq-pro-skel-row" },
          h("span", { className: "hq-pro-skel is-tile" }),
          h(
            "span",
            { className: "hq-pro-skel-lines" },
            h("span", { className: cx("hq-pro-skel is-bar", i % 2 ? "is-w60" : "is-w75") }),
            h("span", { className: cx("hq-pro-skel is-bar is-thin", i % 2 ? "is-w40" : "is-w50") })
          )
        )
      );
    }
    return h(CardBox, null, out);
  }

  function LoadingPage() {
    return h(
      "div",
      { className: "hq-pro-loading", "aria-busy": "true", "aria-label": "Loading Proactivity" },
      h(
        "div",
        { className: "hq-pro-skel-head" },
        h("span", { className: "hq-pro-skel is-hero" }),
        h(
          "span",
          { className: "hq-pro-skel-lines" },
          h("span", { className: "hq-pro-skel is-bar is-title" }),
          h("span", { className: "hq-pro-skel is-bar is-thin is-w60" })
        )
      ),
      h("span", { className: "hq-pro-skel is-tabs" }),
      h(SkeletonRows, { rows: 2 }),
      h(SkeletonRows, { rows: 3 })
    );
  }

  function ErrorPage({ detail, onRetry }) {
    return h(
      "div",
      { className: "hq-pro-problem", role: "alert" },
      h(Tile, { icon: "warning", tone: "orange", size: 44 }),
      h("h1", { className: "hq-pro-problem-title" }, "Proactivity didn't load"),
      h("p", { className: "hq-pro-problem-text" }, "This page couldn't reach Hermes. Check that Hermes is running, then try again."),
      detail ? h("p", { className: "hq-pro-problem-detail" }, detail) : null,
      h(Btn, { size: "md", onClick: onRetry }, "Try Again")
    );
  }

  // ---- The top: tile, name, one status line, the tabs and the switch ------------------------

  function TabBar({ tab, onTab, counts }) {
    const TABS = tabList();
    const onKey = function (e, idx) {
      let next = -1;
      if (e.key === "ArrowRight") next = (idx + 1) % TABS.length;
      else if (e.key === "ArrowLeft") next = (idx + TABS.length - 1) % TABS.length;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = TABS.length - 1;
      if (next === -1) return;
      if (e.preventDefault) e.preventDefault();
      onTab(TABS[next][0]);
      const list = e.currentTarget && e.currentTarget.parentNode;
      const target = list && list.children ? list.children[next] : null;
      if (target && target.focus) target.focus();
    };
    return h(
      "div",
      { className: "hq-pro-tabs", role: "tablist", "aria-label": "Proactivity sections" },
      TABS.map(function (entry, idx) {
        const id = entry[0];
        const active = tab === id;
        const info = counts[id] || {};
        return h(
          "button",
          {
            key: id,
            type: "button",
            role: "tab",
            id: "hq-pro-tab-" + id,
            "aria-selected": active,
            "aria-controls": "hq-pro-panel-" + id,
            tabIndex: active ? 0 : -1,
            className: cx("hq-pro-tab", active && "is-on"),
            onClick: function () { onTab(id); },
            onKeyDown: function (e) { onKey(e, idx); },
          },
          h("span", { className: "hq-pro-tab-label" }, entry[1]),
          info.count ? h("span", { className: "hq-pro-tab-count" }, String(info.count)) : null,
          info.alert ? h("span", { className: "hq-pro-tab-alert", role: "img", "aria-label": "Something is overdue" }) : null
        );
      })
    );
  }

  function TopBar({ overview, state, showTabs, tab, onTab, counts, app }) {
    const st = overview.status;
    return h(
      "header",
      { className: cx("hq-pro-top", showTabs && "has-tabs") },
      h(
        "div",
        { className: "hq-pro-hero" },
        h(Tile, { icon: state.icon, tone: state.tone, size: 44 }),
        h(
          "div",
          { className: "hq-pro-hero-copy" },
          h("h1", { className: "hq-pro-title" }, h("span", null, "Proactivity"), h("span", { className: "hq-pro-beta" }, "Beta")),
          h(
            "div",
            { className: "hq-pro-status" },
            h(Dot, { tone: state.dot }),
            h("span", { className: "hq-pro-status-text" }, state.text),
            state.details
              ? h("button", { type: "button", className: "hq-pro-link", onClick: function () { app.openSheet({ kind: "trouble" }); } }, "Details")
              : null,
            state.resume
              ? h(
                  "button",
                  { type: "button", className: "hq-pro-link", disabled: app.isPending("setting:paused_until"), onClick: app.resume },
                  "Resume"
                )
              : null
          )
        )
      ),
      showTabs ? h(TabBar, { tab: tab, onTab: onTab, counts: counts }) : null,
      // In Hermes HQ the switch lives on the app's own settings page.
      inHQ()
        ? null
        : h(Switch, {
            label: "Proactivity",
            checked: !!st.enabled,
            busy: app.isPending("head"),
            onChange: function (on) { app.turn(on); },
          })
    );
  }

  // ---- Off: what it does, two things to choose, and the button ------------------------------

  // What a task in a check-in looks like. A picture only: nothing on it can be pressed.
  function SampleCard() {
    return h(
      "div",
      { className: "hq-pro-sample", "aria-hidden": "true" },
      h("div", { className: "hq-pro-sample-tag" }, "What a check-in brings"),
      h(
        "div",
        { className: "hq-pro-sample-bubble" },
        "Morning. Two things are worth a look today, and one is ready to start."
      ),
      h(
        "div",
        { className: "hq-pro-task is-sample" },
        h(
          "div",
          { className: "hq-pro-task-top" },
          h(Tile, { icon: "pencil", tone: "tint", size: 38 }),
          h("span", { className: "hq-pro-task-count" }, "1 of 2")
        ),
        h("div", { className: "hq-pro-task-title" }, "Draft the Tuesday standup notes"),
        h("p", { className: "hq-pro-task-pitch" }, "Three things you left open are on Tuesday's agenda. A first draft would take a minute."),
        h("p", { className: "hq-pro-task-source" }, "Calendar · Tue, " + clockWords("09:00")),
        h(
          "div",
          { className: "hq-pro-sample-actions" },
          h("span", { className: "hq-pro-sample-btn is-on" }, "Start"),
          h("span", { className: "hq-pro-sample-btn" }, "Hide")
        )
      )
    );
  }

  function Welcome({ overview, wide, app }) {
    const cfg = overview.status.settings || {};
    const [time, setTime] = useState(padTime(morningTime(cfg)));
    const [place, setPlace] = useState(cfg.finds_go_to || "chat");
    const days = Math.max(1, Math.round(Number(cfg.scan_lookback_hours || 72) / 24));
    const points = [
      ["list", "Keeps track", "Notes what is left open in your chats with this bot, and closes it when the chat shows it got done."],
      ["bubble", "Speaks up", "When something is due or has gone quiet, the bot looks into it and tells you."],
      ["sunrise", "Checks in each morning", "One short message with tasks that are ready to start. Nothing when nothing is timely."],
    ];
    const turningOn = app.isPending("head");
    const card = h(
      "div",
      { className: "hq-pro-welcome-main" },
      h(
        "div",
        { className: "hq-pro-welcome-head" },
        h(Tile, { icon: "sunrise", tone: "tint", size: 56 }),
        h("h2", { className: "hq-pro-welcome-title" }, "Keep track without the noise"),
        h("p", { className: "hq-pro-welcome-sub" }, FEATURE_LINE)
      ),
      h(
        CardBox,
        null,
        points.map(function (point) {
          return h(Row, { key: point[1], icon: point[0], tone: "tint", title: point[1], sub: point[2], className: "is-point" });
        })
      ),
      h(Guarantee, { title: "Read-only, always", text: "Nothing is sent, booked, paid, posted or deleted without you." }),
      h(
        Group,
        { title: "Before you start" },
        h(
          CardBox,
          null,
          h(
            Row,
            { icon: "sunrise", tone: "orange", title: "Morning check-in" },
            h(TimePick, { label: "Morning check-in time", value: time, onChange: setTime })
          ),
          h(
            Row,
            { icon: "bubble", tone: "tint", title: "Where it tells you" },
            h(Pick, {
              label: "Where it tells you",
              value: place,
              onChange: setPlace,
              options: PLACES.map(function (p) { return [p[0], p[1]]; }),
            })
          )
        )
      ),
      h(
        Btn,
        {
          size: "md",
          wide: true,
          className: "hq-pro-cta",
          busy: turningOn,
          onClick: function () { app.turn(true, { checkin_time: time, finds_go_to: place }); },
        },
        turningOn ? "Turning on…" : "Turn On Proactivity"
      ),
      h(
        "p",
        { className: "hq-pro-foot is-center" },
        cfg.scan_recent_chats === false
          ? "It starts from now. Reading your chats is off in Settings."
          : "First reads the last " + plural(days, "day") + " of your chats with this bot."
      ),
      h("p", { className: "hq-pro-foot is-center" }, READS_LINE)
    );
    return h("div", { className: cx("hq-pro-welcome", wide && "is-wide") }, card, wide ? h(SampleCard, null) : null);
  }

  // [proactivity-080] Off, inside Hermes HQ: the app turns it on, so this page only says where.
  function OffInHQ() {
    return h(
      CardBox,
      null,
      h(Empty, { title: "Proactivity is off for this bot.", sub: HQ_SETTINGS_LINE })
    );
  }

  // [proactivity-080] The one line under every tab inside Hermes HQ.
  function HQSettingsLine() {
    return h("p", { className: "hq-pro-foot is-center" }, HQ_SETTINGS_LINE);
  }

  // ---- Today --------------------------------------------------------------------------------

  // What is waiting on you here, what the bot will say next, and what went to Tasks › Ideas.
  function sortFinds(offers) {
    const out = { waiting: [], coming: [], ideas: [] };
    (offers || []).forEach(function (offer) {
      if (offer.delivered_to === "ideas") out.ideas.push(offer);
      else if (offer.delivered_to === "checkin" || (offer.delivered_to === "chat" && !offer.said_at)) out.coming.push(offer);
      else out.waiting.push(offer);
    });
    out.waiting.sort(function (a, b) { return Number(b.tier || 0) - Number(a.tier || 0); });
    return out;
  }

  function categoryOf(key) {
    return CATEGORIES[key] || { label: upperFirst(String(key || "Suggestion").replace(/_/g, " ")), icon: "lightbulb" };
  }

  function FindCard({ offer, app }) {
    const [more, setMore] = useState(false);
    const said = offer.delivered_to === "chat" && !!offer.said_at;
    const urgent = Number(offer.tier || 0) >= 2;
    const cat = categoryOf(offer.category);
    const busy = app.isPending("offer:" + offer.id);
    const summary = String(offer.summary || "");
    const long = summary.length > 150;
    const why = said
      ? "The bot messaged you about this " + ago(offer.said_at) + "."
      : offer.why
        ? String(offer.why)
        : offer.suggested_action
          ? "Next: " + offer.suggested_action
          : "";

    const done = function () {
      if (!offer.draft_content) {
        app.respond(offer, "accept");
        return;
      }
      // The answer is recorded only once the draft is really on the clipboard.
      copyText(offer.draft_content).then(function (copied) {
        if (!copied) {
          app.notify("Couldn't copy it. Select the draft and copy it by hand; nothing was marked done.", { tone: "error" });
          return;
        }
        app.respond(offer, "edited_accept");
      });
    };

    return h(
      "article",
      { className: cx("hq-pro-find", urgent && "is-urgent", busy && "is-busy") },
      h(
        "div",
        { className: "hq-pro-find-meta" },
        h(Icon, { name: cat.icon, size: 15 }),
        h("span", { className: "hq-pro-find-cat" }, cat.label),
        urgent ? h("span", { className: "hq-pro-urgent" }, h(Dot, { tone: "orange" }), "Time-sensitive") : null,
        h("span", { className: "hq-pro-find-time" }, ago(offer.created_at)),
        said
          ? null
          : h(IconBtn, {
              icon: "ellipsis",
              label: "More for " + offer.title,
              menu: true,
              expanded: app.isMenuOpen("find:" + offer.id),
              onClick: function (e) {
                app.openMenu(e, "More", [
                  { label: "Dismiss", icon: "x", onSelect: function () { app.respond(offer, "dismiss"); } },
                ], "find:" + offer.id);
              },
            })
      ),
      h("h3", { className: "hq-pro-find-title" }, offer.title),
      summary ? h("p", { className: cx("hq-pro-find-summary", !more && "is-clamped") }, summary) : null,
      long
        ? h(
            "button",
            { type: "button", className: "hq-pro-link is-start", "aria-expanded": more, onClick: function () { setMore(!more); } },
            more ? "Less" : "More"
          )
        : null,
      offer.draft_content ? h(DraftWell, { text: offer.draft_content, onCopied: app.copied }) : null,
      why ? h("p", { className: "hq-pro-note" }, why) : null,
      h(
        "div",
        { className: "hq-pro-actions" },
        said
          ? [
              h(Btn, { key: "yes", kind: "outline", icon: "thumb-up", busy: busy, onClick: function () { app.respond(offer, "accept"); } }, "Helpful"),
              h(Btn, { key: "no", kind: "outline", icon: "thumb-down", disabled: busy, onClick: function () { app.respond(offer, "dismiss"); } }, "Not helpful"),
            ]
          : [
              h(Btn, { key: "done", icon: offer.draft_content ? "copy" : "check", busy: busy, onClick: done }, offer.draft_content ? "Copy & Done" : "Done"),
              h(
                Btn,
                {
                  key: "later",
                  kind: "soft",
                  trail: "chevron-down",
                  menu: true,
                  expanded: app.isMenuOpen("later:" + offer.id),
                  disabled: busy,
                  onClick: function (e) {
                    app.openMenu(e, "Later", LATER.map(function (choice) {
                      return { label: choice[1], icon: "clock", onSelect: function () { app.respond(offer, "snooze", choice[0]); } };
                    }), "later:" + offer.id);
                  },
                },
                "Later"
              ),
            ]
      )
    );
  }

  // Finds that need nothing from you here: one folded row each, opened to see or remove them.
  function QuietGroups({ coming, ideas, app }) {
    const [open, setOpen] = useState(null);
    if (coming.length === 0 && ideas.length === 0) return null;
    const toggle = function (id) { setOpen(open === id ? null : id); };
    const rows = function (list) {
      return h(
        "div",
        { className: "hq-pro-fold" },
        list.map(function (offer) {
          return h(
            "div",
            { key: offer.id, className: "hq-pro-mini" },
            h(
              "div",
              { className: "hq-pro-row-copy" },
              h("div", { className: "hq-pro-mini-title" }, offer.title),
              h("div", { className: "hq-pro-row-sub" }, categoryOf(offer.category).label + " · " + ago(offer.created_at))
            ),
            h(
              Btn,
              { kind: "ghost", className: "hq-pro-quiet-btn", busy: app.isPending("offer:" + offer.id), onClick: function () { app.respond(offer, "dismiss"); } },
              "Remove"
            )
          );
        })
      );
    };
    return h(
      CardBox,
      { className: "hq-pro-quiet" },
      coming.length
        ? h(Disclose, {
            icon: "sunrise",
            tone: "tint",
            title: "Coming up in the next check-in",
            count: coming.length,
            open: open === "coming",
            onClick: function () { toggle("coming"); },
          })
        : null,
      coming.length && open === "coming" ? rows(coming) : null,
      ideas.length
        ? h(Disclose, {
            icon: "lightbulb",
            tone: "tint",
            title: "Sent to Tasks › Ideas",
            count: ideas.length,
            open: open === "ideas",
            onClick: function () { toggle("ideas"); },
          })
        : null,
      ideas.length && open === "ideas" ? rows(ideas) : null
    );
  }

  // A task from a check-in, drawn the way the chat draws it.
  function TaskCard({ card, index, total, app }) {
    const busy = app.isPending("task:" + card.card_id);
    return h(
      "article",
      { className: "hq-pro-task" },
      h(
        "div",
        { className: "hq-pro-task-top" },
        h(Tile, { icon: DECK_ICONS[card.icon] || "lightbulb", tone: "tint", size: 38 }),
        total > 1 ? h("span", { className: "hq-pro-task-count" }, index + 1 + " of " + total) : h("span", { className: "hq-pro-task-count" }),
        h(IconBtn, {
          icon: "ellipsis",
          label: "More for " + (card.title || "this task"),
          menu: true,
          expanded: app.isMenuOpen("task:" + card.card_id),
          onClick: function (e) {
            app.openMenu(e, "More", [
              { label: "Mark Already Started", icon: "play", onSelect: function () { app.taskAction(card, "start"); } },
            ], "task:" + card.card_id);
          },
        })
      ),
      h("h3", { className: "hq-pro-task-title" }, card.title || "A task"),
      card.pitch ? h("p", { className: "hq-pro-task-pitch" }, card.pitch) : null,
      card.source ? h("p", { className: "hq-pro-task-source" }, card.source) : null,
      h(
        "div",
        { className: "hq-pro-task-foot" },
        h("span", { className: "hq-pro-task-status" }, h(Icon, { name: "bubble", size: 14 }), "Waiting in this bot's chat"),
        h(Btn, { kind: "outline", busy: busy, onClick: function () { app.taskAction(card, "hide"); } }, "Hide")
      )
    );
  }

  function checkinFacts(ck) {
    const outcome = OUTCOMES[ck.outcome] || { label: "Done", dot: "hollow" };
    const tasks = (ck.card_ids || []).length;
    const read = Number(ck.tool_calls || 0);
    const stopped = Number(ck.blocked_calls || 0);
    const facts = [outcome.label];
    if (tasks > 0) facts.push(plural(tasks, "task"));
    if (read > 0) facts.push(plural(read, "thing") + " read");
    if (stopped > 0) facts.push(stopped + " stopped");
    return { dot: outcome.dot, line: facts.join(" · ") };
  }

  // Recent check-ins down a thin rail: a dot for how each went, when, and what it did.
  function CheckinTimeline({ checkins, limit, dated }) {
    return h(
      "ol",
      { className: "hq-pro-timeline" },
      checkins.slice(0, limit).map(function (ck) {
        const facts = checkinFacts(ck);
        const stamp = dated ? [dayHeading(ck.started_at), timeOfDay(ck.started_at)].filter(Boolean).join(", ") : ago(ck.started_at);
        return h(
          "li",
          { key: ck.id, className: "hq-pro-tl-row" },
          h("span", { className: "hq-pro-tl-mark" }, h(Dot, { tone: facts.dot })),
          h(
            "div",
            { className: "hq-pro-tl-body" },
            h(
              "div",
              { className: "hq-pro-tl-line" },
              h("span", { className: "hq-pro-tl-title" }, SLOT_LABELS[ck.slot] || "Check-in"),
              h("span", { className: "hq-pro-tl-time" }, stamp)
            ),
            h("div", { className: "hq-pro-row-sub" }, facts.line)
          )
        );
      })
    );
  }

  // The schedule as four facts. Today's side card and the schedule sheet both show these.
  function scheduleFacts(overview) {
    const st = overview.status;
    const cfg = st.settings || {};
    const next = nextCheckin(st);
    const trouble = scheduleTrouble(st);
    const usage = usageFor(st);
    const looks = cfg.scout_tools_enabled === false ? 0 : Number(cfg.live_radar_hours || 0);
    const reached = usage.limit > 0 && usage.used >= usage.limit;
    const held = looks > 0 && nudgesPaused(st);
    const paused = pausedUntil(st);
    const checkinTrouble = trouble && (trouble.morning || trouble.midday);
    return [
      {
        icon: "sunrise",
        tone: checkinTrouble ? "orange" : "tint",
        title: "Next check-in",
        value: checkinTrouble ? "Not scheduled" : next ? next.text : "None",
        sub: checkinTrouble
          ? troubleWords(trouble) + "."
          : paused
            ? paused.words + "."
            : next
              ? (next.slot === "midday" ? "Midday" : "Morning") + ", in this bot's chat"
              : keepsTrackOnly(cfg)
                ? "Speak Up is off."
                : inHQ()
                  ? HQ_SETTINGS_LINE
                  : "Turn one on in Settings.",
      },
      {
        icon: "radar",
        tone: held ? "orange" : looks ? "tint" : "grey",
        title: "Daytime Heads-Ups",
        value: held ? "Paused until tomorrow" : looks ? "Every " + looks + " hours" : "Off",
        sub: held ? "Today's extra nudges are used." : looks ? "Quiet unless something is urgent." : null,
      },
      {
        icon: "moon",
        tone: eveningOn(cfg) ? "tint" : "grey",
        title: "Night-Before Heads-Up",
        value: eveningOn(cfg) ? clockWords(cfg.evening_time || "20:30") : "Off",
        sub: eveningOn(cfg) ? "Only if something early tomorrow needs it." : null,
      },
      {
        icon: "moon",
        tone: "ink",
        title: "Quiet hours",
        value: clockWords(cfg.quiet_start) + " – " + clockWords(cfg.quiet_end),
        sub: st.quiet_hours_active ? "On now. The bot does not message you." : null,
      },
      {
        icon: "bubble",
        tone: reached ? "orange" : "grey",
        title: usage.label,
        value: usage.used + " of " + usage.limit,
        sub: reached
          ? usage.label === "Nudges Today" ? "Today's extra nudges are used. Check-ins still come." : "Today's limit is reached."
          : usage.label === "Nudges Today" ? "Beyond scheduled check-ins." : null,
      },
    ];
  }

  function FactRows({ overview }) {
    return scheduleFacts(overview).map(function (fact) {
      return h(
        Row,
        { key: fact.title, icon: fact.icon, tone: fact.tone, title: fact.title, sub: fact.sub },
        h("span", { className: "hq-pro-value" }, fact.value)
      );
    });
  }

  function lookStatus(overview, checking) {
    const last = overview.status.last_check;
    return {
      line: checking ? "Scanning recent chats…" : last && last.at ? "Chats scanned " + ago(last.at) : "No chats scanned yet",
      sub: checking
        ? "This can take a minute. You can leave this page."
        : last && last.summary
          ? lookWords(last.summary)
          : "Scans your 1:1 chats on its own through the day.",
    };
  }

  function checkinHint(overview) {
    const running = (lastCheckin(overview) || {}).outcome === "running";
    if (running) return "Writing a check-in in this bot's chat…";
    const cfg = (overview.status && overview.status.settings) || {};
    return cfg.scout_tools_enabled === false
      ? "Posts a check-in in this bot's chat."
      : "Checks connected apps and posts in this bot's chat.";
  }

  function LookActions({ overview, stacked, app }) {
    const running = (lastCheckin(overview) || {}).outcome === "running";
    return h(
      "div",
      { className: cx("hq-pro-look-actions", stacked && "is-stacked") },
      h(
        "div",
        { className: "hq-pro-look-row" },
        h(Btn, { size: "md", icon: "bubble", wide: stacked, busy: app.isPending("checkin"), disabled: running, onClick: app.checkInNow }, "Check In Now"),
        stacked
          ? null
          : h(IconBtn, {
              icon: "eye",
              label: "What the next check-in will see",
              className: "is-soft",
              busy: app.isPending("preview"),
              onClick: app.openPreview,
            })
      ),
      h("p", { className: "hq-pro-action-hint" }, checkinHint(overview))
    );
  }

  function ChatScanRow({ overview, checking, app }) {
    const last = overview.status.last_check;
    const sub = checking
      ? "Scanning recent chats… This can take a minute."
      : last && last.at
        ? upperFirst(ago(last.at)) + (last.summary ? " · " + lookWords(last.summary) : ".")
        : "Not yet. Reads your 1:1 chats on its own.";
    return h(
      Row,
      {
        icon: "magnifier",
        tone: checking ? "tint" : "grey",
        title: "Chats Scanned",
        sub: sub,
      },
      h(
        Btn,
        {
          kind: "soft",
          busy: checking || app.isPending("look"),
          onClick: app.lookNow,
        },
        "Update Open Items"
      )
    );
  }

  function ChatScanCard({ overview, checking, inset, app }) {
    return h(
      Group,
      {
        title: "Chat scan",
        foot: "Update Open Items reads your 1:1 chats again. Nothing is sent.",
      },
      h(CardBox, { className: inset ? "is-inset" : null }, h(ChatScanRow, { overview: overview, checking: checking, app: app }))
    );
  }

  // The phone's first card: how chat scanning is going, and one clear check-in action.
  function PulseBar({ overview, checking, app }) {
    const st = overview.status;
    const usage = usageFor(st);
    const reached = usage.limit > 0 && usage.used >= usage.limit;
    const flag = scheduleTrouble(st) ? "Not scheduled" : reached ? "Daily limit reached" : null;
    const words = lookStatus(overview, checking);
    return h(
      "section",
      { className: "hq-pro-card hq-pro-pulse", "aria-label": "Right now" },
      h(
        "button",
        { type: "button", className: "hq-pro-pulse-top", "aria-label": "Schedule details", onClick: function () { app.openSheet({ kind: "schedule" }); } },
        h(
          "span",
          { className: cx("hq-pro-disc", checking && "is-busy", st.quiet_hours_active && "is-quiet") },
          checking ? h(Spinner, { size: 16 }) : h(Icon, { name: st.quiet_hours_active ? "moon" : "check", size: 17 })
        ),
        h(
          "span",
          { className: "hq-pro-row-copy" },
          h(
            "span",
            { className: "hq-pro-pulse-line" },
            h("span", { className: "hq-pro-pulse-words" }, words.line),
            flag ? h("span", { className: "hq-pro-flag" }, flag) : null
          ),
          h("span", { className: "hq-pro-pulse-sub" }, words.sub)
        ),
        h(Icon, { name: "chevron", size: 14, className: "hq-pro-chevron" })
      ),
      h(LookActions, { overview: overview, app: app })
    );
  }

  // The same on a wide page: a card that stays in view beside the list.
  function ScheduleCard({ overview, app }) {
    return h(
      Group,
      { title: "Schedule" },
      h(
        CardBox,
        null,
        h(FactRows, { overview: overview }),
        h(LookActions, { overview: overview, stacked: true, app: app }),
        h(Disclose, {
          title: "What the next check-in will see",
          busy: app.isPending("preview"),
          onClick: app.openPreview,
        })
      )
    );
  }

  function TodayTab({ overview, checking, wide, app }) {
    const st = overview.status;
    const finds = sortFinds(overview.pending_offers);
    const tasks = (overview.deck_tasks || []).filter(function (card) { return card.status === "pending"; });
    const checkins = overview.checkins || [];
    const next = nextCheckin(st);

    if (!st.enabled) return inHQ() ? h(OffInHQ, null) : h(Welcome, { overview: overview, wide: wide, app: app });

    const missed = missedWords(st.missed_checkin);
    const notice = missed
      ? h(CardBox, { key: "missed" }, h(Row, { icon: "warning", tone: "orange", title: missed.title, sub: missed.sub }))
      : null;
    const waiting = h(
      Group,
      {
        title: "Waiting for you",
        count: finds.waiting.length || null,
        foot: placeNote(st),
      },
      finds.waiting.length === 0
        ? h(
            CardBox,
            null,
            h(Empty, {
              icon: "check-circle",
              title: "You're all caught up.",
              sub: next ? "Next check-in " + lowerFirst(next.text) + "." : null,
            })
          )
        : h(
            "div",
            { className: "hq-pro-finds" },
            finds.waiting.map(function (offer) { return h(FindCard, { key: offer.id, offer: offer, app: app }); })
          )
    );
    const quiet = h(QuietGroups, { coming: finds.coming, ideas: finds.ideas, app: app });
    const deck = tasks.length
      ? h(
          Group,
          {
            title: "Tasks it offered",
            count: tasks.length,
            foot: "Start one from the bot's chat. Hide tells it to skip that topic.",
          },
          h(
            "div",
            { className: cx("hq-pro-tasks", tasks.length === 1 && "is-single") },
            tasks.map(function (card, idx) {
              return h(TaskCard, { key: card.card_id, card: card, index: idx, total: tasks.length, app: app });
            })
          )
        )
      : null;
    const recent = checkins.length
      ? h(
          Group,
          {
            title: "Recent check-ins",
            action: h("button", { type: "button", className: "hq-pro-link", onClick: function () { app.setTab("history"); } }, "All activity"),
          },
          h(CardBox, { className: "is-padded" }, h(CheckinTimeline, { checkins: checkins, limit: 5 }))
        )
      : null;

    if (wide) {
      return h(
        "div",
        { className: "hq-pro-cols" },
        h("div", { className: "hq-pro-main" }, notice, waiting, quiet, deck),
        h(
          "aside",
          { className: "hq-pro-aside" },
          h(ScheduleCard, { overview: overview, app: app }),
          h(ChatScanCard, { overview: overview, checking: checking, app: app }),
          recent
        )
      );
    }
    return h(
      "div",
      { className: "hq-pro-stack" },
      h(PulseBar, { overview: overview, checking: checking, app: app }),
      notice,
      waiting,
      quiet,
      deck,
      recent
    );
  }

  // The sheets Today opens.

  function ScheduleSheet({ overview, checking, app }) {
    return h(
      Sheet,
      {
        title: "Schedule",
        onClose: app.closeSheet,
        footer: [
          inHQ()
            ? null
            : h(Btn, { key: "settings", kind: "soft", size: "md", icon: "sliders", onClick: function () { app.closeSheet(); app.setTab("settings"); } }, "Change in Settings"),
          h(Btn, { key: "done", size: "md", onClick: app.closeSheet }, "Done"),
        ],
      },
      h(CardBox, { className: "is-inset" }, h(FactRows, { overview: overview })),
      h(ChatScanCard, { overview: overview, checking: checking, inset: true, app: app }),
      inHQ() ? h(HQSettingsLine, null) : null
    );
  }

  function PreviewSheet({ data, app }) {
    const text = String((data && (data.text || data.rendered)) || "").trim();
    return h(
      Sheet,
      {
        title: "What the next check-in will see",
        onClose: app.closeSheet,
        footer: [
          text
            ? h(Btn, { key: "copy", kind: "soft", size: "md", icon: "copy", onClick: function () { copyText(text).then(app.copied); } }, "Copy")
            : null,
          h(Btn, { key: "done", size: "md", onClick: app.closeSheet }, "Done"),
        ],
      },
      h("p", { className: "hq-pro-note" }, "Gathered on this Hermes from your chats and tasks. Looking at it sends nothing."),
      text
        ? h("div", { className: "hq-pro-well is-tall" }, h("div", { className: "hq-pro-well-text" }, text))
        : h(Empty, { title: "Nothing is lined up right now.", sub: "The next check-in will stay quiet unless something comes up." })
    );
  }

  function TroubleSheet({ overview, app }) {
    const trouble = scheduleTrouble(overview.status);
    const gone = !trouble;
    const none = trouble && trouble.state === "unavailable";
    return h(
      Sheet,
      {
        title: gone ? "It is scheduled" : troubleWords(trouble),
        onClose: app.closeSheet,
        footer: [
          gone || none
            ? null
            : h(Btn, { key: "retry", kind: "soft", size: "md", busy: app.isPending("setting:schedule"), onClick: app.retrySchedule }, "Try Again"),
          h(Btn, { key: "done", size: "md", onClick: app.closeSheet }, "Done"),
        ],
      },
      h(
        "p",
        { className: "hq-pro-text" },
        gone
          ? "Hermes has it on its timer now."
          : none
            ? "This Hermes has no timer to run scheduled jobs on, so nothing will be posted on its own."
            : "Your setting is saved, but Hermes refused to put it on its timer. It tries again each time Hermes starts or you change a check-in setting."
      ),
      trouble && trouble.message ? h("p", { className: "hq-pro-note" }, trouble.message) : null,
      gone
        ? null
        : h("p", { className: "hq-pro-note" }, "Everything else keeps working, and Check In Now on Today still posts one whenever you ask.")
    );
  }

  // ---- Open Items ---------------------------------------------------------------------------

  function isClosed(lp) {
    return lp.status === "resolved" || lp.status === "dropped";
  }

  function dueTime(lp) {
    const d = lp.due_at ? validDate(lp.due_at) : null;
    return d ? d.getTime() : null;
  }

  function isOverdue(lp) {
    const due = dueTime(lp);
    return lp.status === "open" && due !== null && due < Date.now();
  }

  // Overdue first, then what is due soonest, then what changed last.
  function sortLoops(list) {
    const rank = function (lp) { return isOverdue(lp) ? 0 : dueTime(lp) !== null ? 1 : 2; };
    return list.slice().sort(function (a, b) {
      const ra = rank(a);
      const rb = rank(b);
      if (ra !== rb) return ra - rb;
      if (ra < 2) return dueTime(a) - dueTime(b);
      return String(b.updated_at || "").localeCompare(String(a.updated_at || ""));
    });
  }

  function countLoops(loops) {
    const out = { open: 0, snoozed: 0, closed: 0, overdue: 0 };
    (loops || []).forEach(function (lp) {
      if (isClosed(lp)) out.closed += 1;
      else if (lp.status === "snoozed") out.snoozed += 1;
      else if (lp.status === "open") out.open += 1;
      if (isOverdue(lp)) out.overdue += 1;
    });
    return out;
  }

  // The first thing a row says after its title: the date, and how pressing it is.
  function dueAccent(lp) {
    if (lp.status === "snoozed" && lp.snoozed_until) {
      return { icon: "moon", text: "Back " + (shortDay(lp.snoozed_until) || "later"), tone: "muted" };
    }
    if (!lp.due_at || !validDate(lp.due_at)) return null;
    if (isOverdue(lp)) return { dot: "red", text: "Overdue · " + monthDay(lp.due_at), tone: "red" };
    const distance = dayDistance(lp.due_at);
    if (distance === 0) return { dot: "orange", text: "Due today", tone: "orange" };
    return { icon: "calendar", text: distance === 1 ? "Tomorrow" : shortDay(lp.due_at), tone: "muted" };
  }

  function kindOf(key) {
    return KINDS[key] || { label: upperFirst(String(key || "Open item").replace(/_/g, " ")), short: "Other", icon: "list" };
  }

  function closedLine(lp) {
    const how = lp.status === "resolved" ? "Done" : "Dropped";
    const who = lp.resolved_by ? CLOSED_BY[lp.resolved_by] || String(lp.resolved_by).replace(/_/g, " ") : "";
    return who ? how + " · closed by " + who : how;
  }

  // One open item, the way a reminders list draws it: a circle to tick, the title, one quiet line.
  function LoopRow({ lp, app }) {
    const closed = isClosed(lp);
    const busy = app.isPending("loop:" + lp.id);
    const accent = closed ? null : dueAccent(lp);
    const facts = [];
    if (closed) {
      facts.push(closedLine(lp));
    } else {
      facts.push(lp.owner === "bot" ? "The bot said it would" : kindOf(lp.kind).label);
      if (lp.counterparty) facts.push("with " + lp.counterparty);
    }
    return h(
      "div",
      { className: cx("hq-pro-item", isOverdue(lp) && "is-overdue", closed && "is-closed", busy && "is-busy") },
      closed
        ? h(
            "span",
            { className: cx("hq-pro-check", lp.status === "resolved" ? "is-done" : "is-dropped"), "aria-hidden": "true" },
            h(Icon, { name: lp.status === "resolved" ? "check" : "slash", size: lp.status === "resolved" ? 13 : 22 })
          )
        : h(
            "button",
            {
              type: "button",
              role: "checkbox",
              "aria-checked": false,
              "aria-label": "Mark " + lp.title + " done",
              className: "hq-pro-check",
              disabled: busy,
              onClick: function () { app.loopDone(lp); },
            },
            busy ? h(Spinner, { size: 14 }) : null
          ),
      h(
        "button",
        {
          type: "button",
          className: "hq-pro-item-main",
          "aria-haspopup": "dialog",
          onClick: function () { app.openSheet({ kind: "item", id: lp.id }); },
        },
        h(
          "span",
          { className: "hq-pro-row-copy" },
          h("span", { className: "hq-pro-item-title" }, lp.title),
          h(
            "span",
            { className: "hq-pro-item-meta" },
            accent
              ? h(
                  "span",
                  { className: cx("hq-pro-due", "is-" + accent.tone) },
                  accent.dot ? h(Dot, { tone: accent.dot }) : h(Icon, { name: accent.icon, size: 13 }),
                  accent.text
                )
              : null,
            !closed && lp.owner === "bot" ? h(Icon, { name: "bubble", size: 13 }) : null,
            h("span", { className: "hq-pro-item-facts" }, facts.join(" · "))
          ),
          !closed && lp.detail && lp.detail !== lp.title ? h("span", { className: "hq-pro-item-detail" }, lp.detail) : null
        ),
        closed ? null : h(Icon, { name: "chevron", size: 14, className: "hq-pro-chevron" })
      ),
      closed
        ? h(Btn, { kind: "outline", busy: busy, className: "hq-pro-item-end", onClick: function () { app.loopReopen(lp); } }, "Reopen")
        : null
    );
  }

  function watchSchedule(w) {
    const cond = w.condition || {};
    const facts = [];
    if (w.kind === "deadline") {
      const day = plainDay(w.target) || validDate(cond.at) || null;
      facts.push(day ? shortDay(day) : w.target || "A date");
      const warn = REMIND.filter(function (r) { return r[0] === Number(cond.warn_hours); })[0];
      if (warn && warn[0] > 0) facts.push("reminds you " + warn[1]);
    } else if (w.kind === "custom_timer") {
      const every = Number(cond.every_hours || 0);
      const named = CADENCE.filter(function (c) { return c[0] === every; })[0];
      facts.push(named ? named[1] : every > 0 ? "Every " + plural(every, "hour") : "On repeat");
      if (w.target) facts.push(w.target);
    } else if (w.kind === "flight" || w.kind === "event_logistics" || w.kind === "shipment" || w.kind === "reply_watch") {
      const kindInfo = WATCH_DISPLAY[w.kind];
      if (kindInfo) facts.push(kindInfo.label);
      const when = validDate(cond.event_at);
      if (when) facts.push(shortDay(when) + ", " + timeOfDay(when));
      else if (w.target) facts.push(w.target);
      if (cond.auto) facts.push("watched automatically");
    } else {
      facts.push(w.target || "A file");
    }
    if (w.last_triggered_at) facts.push("last raised " + ago(w.last_triggered_at));
    return facts.join(" · ");
  }

  function WatchList({ watches, app }) {
    return h(
      Group,
      {
        title: "Things to watch",
        count: watches.length || null,
        action: h(Btn, { kind: "ghost", icon: "plus", className: "hq-pro-head-btn", onClick: function () { app.openSheet({ kind: "addWatch" }); } }, "Watch"),
        foot: "It speaks up when the date nears, the file changes, or the time comes round.",
      },
      h(
        CardBox,
        null,
        watches.length === 0
          ? h(Empty, { title: "Nothing is being watched.", sub: "Add a date, a file or something to bring up on repeat." })
          : watches.map(function (w) {
              const kind = WATCH_DISPLAY[w.kind] || WATCH_KINDS.deadline;
              return h(
                Row,
                { key: w.id, icon: kind.icon, tone: "tint", title: w.label, sub: watchSchedule(w) },
                h(IconBtn, {
                  icon: "ellipsis",
                  label: "More for " + w.label,
                  menu: true,
                  expanded: app.isMenuOpen("watch:" + w.id),
                  busy: app.isPending("watch:" + w.id),
                  onClick: function (e) {
                    app.openMenu(e, "More", [
                      { label: "Stop Watching", icon: "eye-slash", destructive: true, onSelect: function () { app.stopWatching(w); } },
                    ], "watch:" + w.id);
                  },
                })
              );
            })
      )
    );
  }

  function OpenItemsTab({ overview, checking, wide, app }) {
    const [filter, setFilter] = useState("open");
    const all = overview.loops || [];
    const counts = useMemo(function () { return countLoops(all); }, [all]);
    const loops = useMemo(
      function () {
        const picked = all.filter(function (lp) {
          return filter === "closed" ? isClosed(lp) : lp.status === filter;
        });
        return filter === "closed"
          ? picked.sort(function (a, b) { return String(b.updated_at || "").localeCompare(String(a.updated_at || "")); })
          : sortLoops(picked);
      },
      [all, filter]
    );
    const empty = {
      open: ["Nothing is open.", "What you leave open in your chats with this bot shows up here."],
      snoozed: ["Nothing is snoozed.", "An item you put off waits here until its day."],
      closed: ["Nothing has been closed yet.", null],
    }[filter];

    const list = h(
      Group,
      {
        foot: [
          "Most are picked up from your chats. They are kept apart from your task list. ",
          h(
            "button",
            {
              key: "scan",
              type: "button",
              className: "hq-pro-link is-inline",
              disabled: checking || app.isPending("look"),
              onClick: app.lookNow,
            },
            checking ? "Scanning recent chats…" : "Update Open Items"
          ),
          checking ? null : h("span", { key: "quiet" }, " · Nothing is sent."),
        ],
      },
      h(
        "div",
        { className: "hq-pro-filterbar" },
        h(Chips, {
          label: "Which items",
          value: filter,
          onChange: setFilter,
          options: [
            ["open", "Open", counts.open],
            ["snoozed", "Snoozed", counts.snoozed],
            ["closed", "Closed", counts.closed],
          ],
        }),
        h(
          Btn,
          {
            kind: "soft",
            icon: "plus",
            label: "Add",
            menu: true,
            expanded: app.isMenuOpen("add"),
            className: "hq-pro-add",
            onClick: function (e) {
              app.openMenu(e, "Add", [
                { label: "New item", icon: "list", onSelect: function () { app.openSheet({ kind: "addItem" }); } },
                { label: "Something to watch", icon: "eye", onSelect: function () { app.openSheet({ kind: "addWatch" }); } },
              ], "add");
            },
          },
          "Add"
        )
      ),
      h(
        CardBox,
        null,
        loops.length === 0
          ? h(Empty, { icon: filter === "open" ? "check-circle" : null, title: empty[0], sub: empty[1] })
          : loops.map(function (lp) { return h(LoopRow, { key: lp.id, lp: lp, app: app }); })
      )
    );
    const watching = h(WatchList, { watches: overview.watches || [], app: app });

    if (wide) {
      return h(
        "div",
        { className: "hq-pro-cols" },
        h("div", { className: "hq-pro-main" }, list),
        h("aside", { className: "hq-pro-aside" }, watching)
      );
    }
    return h("div", { className: "hq-pro-stack" }, list, watching);
  }

  // The sheets Open Items opens.

  function Field({ label, hint, children }) {
    return h(
      "div",
      { className: "hq-pro-field" },
      h("div", { className: "hq-pro-label" }, label, hint ? h("span", { className: "hq-pro-label-hint" }, hint) : null),
      children
    );
  }

  function TextInput(props) {
    const next = Object.assign({}, props, { className: cx("hq-pro-input", props.className) });
    return Input ? h(Input, next) : h("input", next);
  }

  const DATE_PICKS = [["today", "Today"], ["tomorrow", "Tomorrow"], ["next week", "Next week"], ["pick", "Pick…"]];

  function dateWords(value) {
    const preset = DATE_PICKS.filter(function (p) { return p[0] === value; })[0];
    if (preset) return preset[1];
    const day = plainDay(value);
    return day ? shortDay(day) : String(value || "");
  }

  // A date, by one tap for the common ones. `value` is undefined until it is touched, "" when the
  // date was taken off, and otherwise a word Hermes reads ("tomorrow") or a day ("2026-03-20").
  function DateField({ label, current, value, onChange }) {
    const [picking, setPicking] = useState(false);
    const shown = value === undefined ? (current ? shortDay(current) : "") : value ? dateWords(value) : "";
    const isDay = /^\d{4}-\d{2}-\d{2}$/.test(String(value || ""));
    return h(
      Field,
      { label: label, hint: "Optional" },
      shown
        ? h(
            "div",
            { className: "hq-pro-datechip" },
            h(Icon, { name: "calendar", size: 14 }),
            h("span", null, shown),
            h(
              "button",
              { type: "button", className: "hq-pro-datechip-x", "aria-label": "Remove the date", onClick: function () { setPicking(false); onChange(""); } },
              h(Icon, { name: "x", size: 12 })
            )
          )
        : null,
      h(Chips, {
        small: true,
        label: label,
        options: DATE_PICKS,
        value: picking || isDay ? "pick" : value || "",
        onChange: function (next) {
          if (next === "pick") {
            setPicking(true);
            return;
          }
          setPicking(false);
          onChange(next);
        },
      }),
      picking || isDay
        ? h("input", {
            type: "date",
            className: "hq-pro-input",
            "aria-label": label,
            value: isDay ? value : "",
            min: isoDay(new Date()),
            onChange: function (e) { if (e.target.value) onChange(e.target.value); },
          })
        : null
    );
  }

  function kindChips() {
    return Object.keys(KINDS).map(function (key) { return [key, KINDS[key].short, null, KINDS[key].icon]; });
  }

  function ItemSheet({ lp, app }) {
    const [title, setTitle] = useState(lp.title || "");
    const [kind, setKind] = useState(lp.kind || "waiting_on");
    const [due, setDue] = useState(undefined);
    const [who, setWho] = useState(lp.counterparty || "");
    const [later, setLater] = useState(false);
    const closed = isClosed(lp);
    const busy = app.isPending("loop:" + lp.id);

    const patch = {};
    if (title.trim() && title.trim() !== String(lp.title || "")) patch.title = title.trim();
    if (kind !== lp.kind) patch.kind = kind;
    if (who.trim() !== String(lp.counterparty || "")) patch.counterparty = who.trim();
    // The date is only sent when it was touched; an emptied one clears it.
    if (due !== undefined && !(due === "" && !lp.due_at)) patch.due_at = due;
    const changed = Object.keys(patch).length > 0 && !!title.trim();

    const save = function () {
      if (!changed) return;
      app.loopSave(lp, patch).then(function (ok) { if (ok) app.closeSheet(); });
    };
    const reopen = h(
      Btn,
      { key: "reopen", kind: closed ? "primary" : "soft", size: "md", busy: closed && busy, onClick: function () { app.closeSheet(); app.loopReopen(lp); } },
      "Reopen"
    );

    const about = [
      lp.detail && lp.detail !== lp.title ? h("p", { key: "detail", className: "hq-pro-text" }, lp.detail) : null,
      lp.prep_artifact ? h(DraftWell, { key: "draft", text: lp.prep_artifact, onCopied: app.copied }) : null,
      closed ? h("p", { key: "closed", className: "hq-pro-note" }, upperFirst(closedLine(lp)) + ".") : null,
      lp.status === "snoozed" && lp.snoozed_until
        ? h("p", { key: "back", className: "hq-pro-note" }, "Comes back " + (shortDay(lp.snoozed_until) || "later") + ".")
        : null,
    ];

    if (closed) {
      return h(
        Sheet,
        {
          title: lp.title,
          onClose: app.closeSheet,
          footer: [h(Btn, { key: "done", kind: "soft", size: "md", onClick: app.closeSheet }, "Done"), reopen],
        },
        about,
        h(
          "p",
          { className: "hq-pro-note" },
          [kindOf(lp.kind).label, lp.counterparty ? "with " + lp.counterparty : null, lp.due_at ? "was due " + shortDay(lp.due_at) : null]
            .filter(Boolean)
            .join(" · ")
        )
      );
    }

    return h(
      Sheet,
      {
        title: "Item",
        onClose: app.closeSheet,
        footer: [
          h(
            Btn,
            { key: "drop", kind: "danger", size: "md", disabled: busy, className: "hq-pro-push", onClick: function () { app.closeSheet(); app.loopDrop(lp); } },
            "Drop Item"
          ),
          lp.status === "snoozed"
            ? reopen
            : h(
                Btn,
                { key: "later", kind: "soft", size: "md", trail: "chevron-down", disabled: busy, onClick: function () { setLater(!later); } },
                "Later"
              ),
          h(Btn, { key: "save", size: "md", busy: busy, disabled: !changed, onClick: save }, "Save"),
        ],
      },
      about,
      h(
        Field,
        { label: "Title" },
        h(TextInput, { value: title, "aria-label": "Title", onChange: function (e) { setTitle(e.target.value); } })
      ),
      h(Field, { label: "Kind" }, h(Chips, { small: true, label: "Kind", options: kindChips(), value: kind, onChange: setKind })),
      h(DateField, { label: "Date", current: lp.due_at, value: due, onChange: setDue }),
      h(
        Field,
        { label: "With whom", hint: "Optional" },
        h(TextInput, {
          value: who,
          "aria-label": "With whom",
          placeholder: "A person, team or company",
          onChange: function (e) { setWho(e.target.value); },
        })
      ),
      later
        ? h(
            Field,
            { label: "Bring it back" },
            h(Chips, {
              small: true,
              label: "Bring it back",
              options: LATER,
              value: "",
              onChange: function (hours) { app.closeSheet(); app.loopSnooze(lp, Number(hours)); },
            })
          )
        : null
    );
  }

  function AddItemSheet({ app }) {
    const [title, setTitle] = useState("");
    const [kind, setKind] = useState("waiting_on");
    const [due, setDue] = useState(undefined);
    const [who, setWho] = useState("");
    const busy = app.isPending("loop:new");
    const submit = function (e) {
      if (e && e.preventDefault) e.preventDefault();
      if (!title.trim() || busy) return;
      app
        .addLoop({ kind: kind, title: title.trim(), due_at: due || null, counterparty: who.trim() })
        .then(function (ok) { if (ok) app.closeSheet(); });
    };
    return h(
      Sheet,
      {
        title: "New open item",
        focusFirst: true,
        onClose: app.closeSheet,
        footer: [
          h(Btn, { key: "cancel", kind: "soft", size: "md", onClick: app.closeSheet }, "Cancel"),
          h(Btn, { key: "add", size: "md", busy: busy, disabled: !title.trim(), onClick: submit }, "Add Item"),
        ],
      },
      h(
        "form",
        { className: "hq-pro-form", onSubmit: submit },
        h(
          Field,
          { label: "What is open" },
          h(TextInput, {
            value: title,
            "aria-label": "What is open",
            placeholder: "Waiting on the shelving quote",
            onChange: function (e) { setTitle(e.target.value); },
          })
        ),
        h(Field, { label: "Kind" }, h(Chips, { small: true, label: "Kind", options: kindChips(), value: kind, onChange: setKind })),
        h(DateField, { label: "Date", value: due, onChange: setDue }),
        h(
          Field,
          { label: "With whom", hint: "Optional" },
          h(TextInput, {
            value: who,
            "aria-label": "With whom",
            placeholder: "A person, team or company",
            onChange: function (e) { setWho(e.target.value); },
          })
        )
      )
    );
  }

  function AddWatchSheet({ app }) {
    const [kind, setKind] = useState("deadline");
    const [label, setLabel] = useState("");
    const [day, setDay] = useState(undefined);
    const [warn, setWarn] = useState(24);
    const [path, setPath] = useState("");
    const [every, setEvery] = useState(168);
    const busy = app.isPending("watch:new");
    const ready =
      !!label.trim() && (kind === "deadline" ? !!day : kind === "file_change" ? !!path.trim() : true);
    const submit = function (e) {
      if (e && e.preventDefault) e.preventDefault();
      if (!ready || busy) return;
      const payload = { kind: kind, label: label.trim(), target: "" };
      if (kind === "deadline") {
        payload.target = day;
        payload.warn_hours = Number(warn);
      } else if (kind === "file_change") {
        payload.target = path.trim();
      } else {
        payload.every_hours = Number(every);
      }
      app.addWatch(payload).then(function (ok) { if (ok) app.closeSheet(); });
    };
    return h(
      Sheet,
      {
        title: "Something to watch",
        onClose: app.closeSheet,
        footer: [
          h(Btn, { key: "cancel", kind: "soft", size: "md", onClick: app.closeSheet }, "Cancel"),
          h(Btn, { key: "add", size: "md", busy: busy, disabled: !ready, onClick: submit }, "Start Watching"),
        ],
      },
      h(
        "form",
        { className: "hq-pro-form", onSubmit: submit },
        h(
          "div",
          { className: "hq-pro-options", role: "radiogroup", "aria-label": "What to watch" },
          Object.keys(WATCH_KINDS).map(function (key) {
            const option = WATCH_KINDS[key];
            const active = kind === key;
            return h(
              "button",
              {
                key: key,
                type: "button",
                role: "radio",
                "aria-checked": active,
                className: cx("hq-pro-option", active && "is-on"),
                onClick: function () { setKind(key); },
              },
              h(Tile, { icon: option.icon, tone: active ? "tint" : "grey", size: 32 }),
              h("span", { className: "hq-pro-option-title" }, option.label),
              h("span", { className: "hq-pro-option-sub" }, option.sub)
            );
          })
        ),
        h(
          Field,
          { label: "Name" },
          h(TextInput, {
            value: label,
            "aria-label": "Name",
            placeholder: kind === "file_change" ? "The launch plan" : kind === "custom_timer" ? "Check the backups" : "Release freeze",
            onChange: function (e) { setLabel(e.target.value); },
          })
        ),
        kind === "deadline" ? h(DateField, { label: "Date", value: day, onChange: setDay }) : null,
        kind === "deadline"
          ? h(Field, { label: "Remind me" }, h(Chips, { small: true, label: "Remind me", options: REMIND, value: warn, onChange: setWarn }))
          : null,
        kind === "file_change"
          ? h(
              Field,
              { label: "File on this Hermes" },
              h(TextInput, {
                value: path,
                "aria-label": "File on this Hermes",
                placeholder: "/Users/me/notes/plan.md",
                autoCapitalize: "none",
                autoCorrect: "off",
                spellCheck: false,
                onChange: function (e) { setPath(e.target.value); },
              })
            )
          : null,
        kind === "custom_timer"
          ? h(Field, { label: "How often" }, h(Chips, { small: true, label: "How often", options: CADENCE, value: every, onChange: setEvery }))
          : null
      )
    );
  }

  // ---- History ------------------------------------------------------------------------------

  function inFuture(iso) {
    const d = iso ? validDate(iso) : null;
    return !!d && d.getTime() > Date.now();
  }

  function metricChips(pairs) {
    return pairs
      .filter(function (pair) { return Number(pair[1] || 0) > 0; })
      .map(function (pair) { return pair[0] + " " + Number(pair[1]); });
  }

  // One topic it has seen you start, hide or leave unanswered.
  function learnedTopic(row) {
    const sup = row.suppressed_until;
    const forever = !!sup && String(sup).indexOf("9999") === 0;
    const paused = !forever && inFuture(sup);
    const out = {
      key: "topic:" + row.topic_key,
      title: row.label || row.topic_key,
      chips: metricChips([["Started", row.started], ["Hidden", row.hidden], ["Unanswered", row.ignored]]),
      topic: row,
      held: forever || paused,
    };
    if (forever) {
      out.status = "Hidden";
      out.dot = "hollow";
      out.reason = "Skipped from now on, because you asked never to see it.";
    } else if (paused) {
      out.status = "Paused until " + monthDay(sup);
      out.dot = "orange";
      out.reason =
        Number(row.hidden || 0) === 0 && Number(row.ignored || 0) > 0
          ? "Resting for a little while after going unanswered."
          : "Skipped for now, because you hid it.";
    } else if (Number(row.started || 0) > 0 && Number(row.consecutive_hides || 0) === 0) {
      out.status = "Prioritized";
      out.dot = "green";
      out.reason = "Comes up first, because you started this topic before.";
    } else if (Number(row.ignored || 0) > 0 || Number(row.hidden || 0) > 0) {
      out.status = "Suggested less";
      out.dot = "hollow";
      out.reason = Number(row.hidden || 0) > 0 ? "Comes up less, because you hid it before." : "Comes up a little less after going unanswered.";
    } else {
      out.status = "As usual";
      out.dot = "hollow";
      out.reason = "Suggested as usual.";
    }
    return out;
  }

  // One kind of suggestion, by how you answered the ones it made.
  function learnedKind(row) {
    const paused = inFuture(row.auto_paused_until);
    const out = {
      key: "kind:" + row.category,
      title: categoryOf(row.category).label,
      chips: metricChips([
        ["Taken up", Number(row.accepted || 0) + Number(row.edited || 0)],
        ["Put off", row.snoozed],
        ["Dismissed", row.dismissed],
        ["Unanswered", row.ignored],
      ]),
      kind: row,
      held: paused,
    };
    if (paused) {
      out.status = "Paused until " + monthDay(row.auto_paused_until);
      out.dot = "orange";
      out.reason = "Paused after you dismissed three in a row.";
    } else if (Number(row.threshold) > 0.56) {
      out.status = "Suggested less";
      out.dot = "hollow";
      out.reason = "Comes up less often, because you turned some down. This eases off with time.";
    } else if (Number(row.threshold) < 0.54) {
      out.status = "Prioritized";
      out.dot = "green";
      out.reason = "Comes up a little more readily, because you took these up.";
    } else {
      out.status = "As usual";
      out.dot = "hollow";
      out.reason = "Suggested as usual.";
    }
    out.answered = out.chips.length > 0 || out.status !== "As usual";
    return out;
  }

  // Topics and kinds together, what is paused or hidden first.
  function learnedCards(overview) {
    const topics = (overview.taste || []).map(learnedTopic);
    const kinds = (overview.calibration || []).map(learnedKind);
    const cards = topics.concat(kinds.filter(function (card) { return card.answered; }));
    const held = cards.filter(function (card) { return card.held; });
    const rest = cards.filter(function (card) { return !card.held; });
    return { cards: held.concat(rest), untouched: kinds.filter(function (card) { return !card.answered; }) };
  }

  function LearnedCard({ card, app }) {
    const [open, setOpen] = useState(false);
    const busy = app.isPending("learn:" + card.key);
    return h(
      "div",
      { className: cx("hq-pro-learn", card.held && "is-held") },
      h(
        "button",
        { type: "button", className: "hq-pro-learn-main", "aria-expanded": open, onClick: function () { setOpen(!open); } },
        h("span", { className: "hq-pro-learn-status" }, h(Dot, { tone: card.dot }), card.status),
        h("span", { className: "hq-pro-learn-title" }, card.title),
        card.chips.length
          ? h(
              "span",
              { className: "hq-pro-metrics" },
              card.chips.map(function (chip) { return h("span", { key: chip, className: "hq-pro-metric" }, chip); })
            )
          : null,
        open ? h("span", { className: "hq-pro-learn-reason" }, card.reason) : null
      ),
      card.held
        ? h(Btn, { kind: "outline", busy: busy, className: "hq-pro-learn-allow", onClick: function () { app.allowAgain(card); } }, "Allow Again")
        : null
    );
  }

  function LearnedGroup({ overview, app }) {
    const [more, setMore] = useState(false);
    const learned = learnedCards(overview);
    const nothing = learned.cards.length === 0;
    const untouched = learned.untouched;
    return h(
      Group,
      { title: "What it has learned", foot: "Topics you start come up again; topics you hide are skipped. One tap lets any of them back in." },
      nothing
        ? h(CardBox, null, h(Empty, { title: "Nothing to learn from yet.", sub: "It learns from what you start, hide and leave unanswered." }))
        : h(
            "div",
            { className: "hq-pro-learn-grid" },
            learned.cards.map(function (card) { return h(LearnedCard, { key: card.key, card: card, app: app }); })
          ),
      !nothing && untouched.length
        ? h(
            CardBox,
            null,
            h(Disclose, {
              title: plural(untouched.length, "other kind") + " · suggested as usual",
              open: more,
              onClick: function () { setMore(!more); },
            }),
            more
              ? h("p", { className: "hq-pro-fold-text" }, untouched.map(function (card) { return card.title; }).join(" · "))
              : null
          )
        : null,
      nothing
        ? null
        : h(
            "button",
            { type: "button", className: "hq-pro-link is-start is-danger", onClick: function () { app.openSheet({ kind: "forget" }); } },
            "Forget what it has learned…"
          )
    );
  }

  // Activity lines as they were written by older versions, put into today's words.
  function tidySummary(text) {
    let out = String(text || "")
      .replace(/^(Checked|New suggestion|Changed):\s*/i, "")
      .replace(/^Stopped '([^']+)' in ([a-z]+), which only reads\.?$/i, function (_all, tool, kind) {
        const action = { send_message: "sending a message", terminal: "running a terminal command", write_file: "changing a file", patch: "changing a file" }[tool] || "taking an outside action";
        const whenKind = { morning: "the morning check-in", midday: "the midday check-in", manual: "a check-in", radar: "a daytime heads-up", evening: "the night-before heads-up" }[kind] || "a check-in";
        return "Kept it from " + action + " during " + whenKind + ". It only reads.";
      })
      .replace(/Chief-of-Staff\s+/gi, "")
      .replace(/daytime live radar/gi, "daytime heads-ups")
      .replace(/daytime looks?\b/gi, function (all) { return /s$/i.test(all) ? "daytime heads-ups" : "daytime heads-up"; })
      .replace(/night-before look\b/gi, "night-before heads-up")
      .replace(/^Live radar alerted Bot Chat:/i, "Alerted you in this bot's chat:")
      .replace(/^Reset calibration for all categories\.?$/i, "Forgot what it had learned.")
      .replace(/^Reset calibration for (.+?)\.?$/i, function (_all, what) {
        const key = String(what || "").trim();
        const label = CATEGORIES[key] ? CATEGORIES[key].label.toLowerCase() : key.replace(/_/g, " ");
        return "Forgot what it had learned about " + label + ".";
      })
      .replace(/^Forgot what it had learned about ([a-z]+ [a-z ]+)\.?$/i, function (_all, words) {
        const key = String(words || "").trim().toLowerCase().replace(/\s+/g, "_");
        return CATEGORIES[key] ? "Forgot what it had learned about " + CATEGORIES[key].label.toLowerCase() + "." : _all;
      })
      .replace(/ was (edited accept(ed)?|accept(ed)?)\.$/i, " was marked done.")
      .replace(/ was snoozed\.$/i, " was put off.")
      .replace(/\bfor the brief\b/gi, "for the next check-in")
      .replace(/\bin the brief run\b/gi, "during a check-in")
      .replace(/\bread-only CLI\b/gi, "read-only command-line")
      .replace(/\ballowed read-only CLI tools\b/gi, "allowed command-line tools");
    out = out.replace(/\s+/g, " ").trim();
    return upperFirst(out);
  }

  // The lines of activity that match the filter, with a run of quiet looks folded into one line.
  function activityRows(audit, filter) {
    const rows = [];
    (audit || []).forEach(function (entry) {
      const look = ACTIVITY[entry.event_type] || { group: "other", icon: "clock", tone: "grey" };
      if (filter !== "all" && look.group !== filter) return;
      const day = dayHeading(entry.at);
      const last = rows[rows.length - 1];
      if (entry.event_type === "sweep_quiet" && last && last.quiet && last.day === day) {
        last.count += 1;
        last.from = entry.at;
        return;
      }
      rows.push({
        id: entry.id,
        day: day,
        at: entry.at,
        from: entry.at,
        quiet: entry.event_type === "sweep_quiet",
        count: 1,
        icon: look.icon,
        tone: entry.outcome === "blocked" ? "orange" : look.tone,
        text: tidySummary(entry.summary),
      });
    });
    return rows;
  }

  function ActivityGroup({ overview }) {
    const [filter, setFilter] = useState("all");
    const [all, setAll] = useState(false);
    const audit = overview.audit || [];
    const rows = useMemo(function () { return activityRows(audit, filter); }, [audit, filter]);
    const shown = all ? rows : rows.slice(0, ACTIVITY_FIRST);
    const out = [];
    let lastDay = null;
    shown.forEach(function (row) {
      if (row.day && row.day !== lastDay) {
        out.push(h("li", { key: "day:" + row.day + ":" + row.id, className: "hq-pro-day" }, row.day));
        lastDay = row.day;
      }
      const folded = row.quiet && row.count > 1;
      out.push(
        h(
          "li",
          { key: row.id, className: "hq-pro-tl-row" },
          h("span", { className: cx("hq-pro-tl-mark is-disc", "is-" + row.tone) }, h(Icon, { name: row.icon, size: 13 })),
          h(
            "div",
            { className: "hq-pro-tl-body" },
            h(
              "div",
              { className: "hq-pro-tl-line" },
              h("span", { className: "hq-pro-tl-text" }, folded ? row.count + " quiet looks" : row.quiet ? "A quiet look: " + lowerSentence(row.text) : row.text),
              h("span", { className: "hq-pro-tl-time" }, folded ? timeRange(row.from, row.at) : timeOfDay(row.at) || ago(row.at))
            )
          )
        )
      );
    });
    return h(
      Group,
      { title: "Activity", foot: "What it noted, suggested, closed and stopped." },
      h(Chips, { small: true, label: "Which activity", className: "hq-pro-filter", options: ACTIVITY_FILTERS, value: filter, onChange: function (next) { setFilter(next); setAll(false); } }),
      h(
        CardBox,
        { className: rows.length ? "is-padded" : null },
        rows.length === 0
          ? h(Empty, { title: audit.length === 0 ? "Nothing yet." : "Nothing of this kind yet." })
          : h("ol", { className: "hq-pro-timeline" }, out),
        rows.length > ACTIVITY_FIRST && !all
          ? h(
              "button",
              { type: "button", className: "hq-pro-link is-center", onClick: function () { setAll(true); } },
              "Show earlier"
            )
          : null
      )
    );
  }

  function lowerSentence(text) {
    const s = String(text || "");
    return s ? s.charAt(0).toLowerCase() + s.slice(1) : "";
  }

  function HistoryTab({ overview, wide, app }) {
    const checkins = overview.checkins || [];
    const learned = h(LearnedGroup, { overview: overview, app: app });
    const recent = checkins.length
      ? h(
          Group,
          { title: "Recent check-ins" },
          h(CardBox, { className: "is-padded" }, h(CheckinTimeline, { checkins: checkins, limit: 15, dated: true }))
        )
      : null;
    const activity = h(ActivityGroup, { overview: overview });
    const preview = h(
      CardBox,
      null,
      h(Disclose, {
        icon: "eye",
        tone: "grey",
        title: "What the next check-in will see",
        busy: app.isPending("preview"),
        onClick: app.openPreview,
      })
    );
    if (wide) {
      return h(
        "div",
        { className: "hq-pro-cols" },
        h("div", { className: "hq-pro-main" }, activity, preview),
        h("aside", { className: "hq-pro-aside" }, learned, recent)
      );
    }
    return h("div", { className: "hq-pro-stack" }, learned, recent, activity, preview);
  }

  function ForgetSheet({ app }) {
    return h(Confirm, {
      title: "Forget what it has learned?",
      description: "Every topic and kind of suggestion goes back to being made as usual. Your open items and settings stay.",
      confirmLabel: "Forget",
      destructive: true,
      busy: app.isPending("learn:all"),
      onConfirm: app.forgetLearned,
      onCancel: app.closeSheet,
    });
  }

  // ---- Settings: every change saves as you make it ------------------------------------------

  function pct(minutes) {
    return Math.max(0, Math.min(100, (minutes / 1440) * 100)) + "%";
  }

  // [proactivity-080] What quiet hours really do, the same sentences as the app (ProactivityBeta.quietOverlapNote):
  // a check-in set inside quiet hours still posts at its time; the night-before heads-up is skipped.
  function quietOverlapWords(marks, evening, at) {
    const morning = marks.filter(function (mark) { return mark.id === "morning" && mark.clash; })[0];
    const midday = marks.filter(function (mark) { return mark.id === "midday" && mark.clash; })[0];
    const sentences = [];
    if (morning && midday) sentences.push("The morning and midday check-ins still post at their times, inside quiet hours.");
    else if (morning) sentences.push("The morning check-in still posts at " + at(morning) + ", inside quiet hours.");
    else if (midday) sentences.push("The midday check-in still posts at " + at(midday) + ", inside quiet hours.");
    if (evening && evening.clash) sentences.push("The night-before heads-up is skipped while quiet hours are on.");
    return sentences.join(" ");
  }

  // The day as one line: when it is quiet, when it checks in, when it looks.
  function DayRibbon({ cfg }) {
    const quietStart = minutesOf(cfg.quiet_start, 22, 0);
    const quietEnd = minutesOf(cfg.quiet_end, 8, 0);
    const spans = [];
    if (quietStart !== quietEnd) {
      if (quietStart < quietEnd) spans.push([quietStart, quietEnd]);
      else {
        spans.push([0, quietEnd]);
        spans.push([quietStart, 1440]);
      }
    }
    const marks = [];
    if (morningOn(cfg)) marks.push({ id: "morning", name: "morning check-in", at: minutesOf(morningTime(cfg), 8, 0) });
    if (cfg.midday_checkin) marks.push({ id: "midday", name: "midday check-in", at: minutesOf(cfg.midday_time || "13:00", 13, 0) });
    // [proactivity-080] The night-before heads-up is on the day too, and can clash with quiet hours.
    const evening = eveningOn(cfg) ? { id: "evening", name: "night-before heads-up", at: minutesOf(cfg.evening_time || "20:30", 20, 30) } : null;
    marks.forEach(function (mark) { mark.clash = inQuietHours(mark.at, cfg); });
    if (evening) evening.clash = inQuietHours(evening.at, cfg);
    const clashes = marks.concat(evening ? [evening] : []).filter(function (mark) { return mark.clash; });
    const looks = lookHours(cfg);
    const words = [];
    const at = function (mark) { return clockWords(padTime(Math.floor(mark.at / 60) + ":" + String(mark.at % 60).padStart(2, "0"))); };
    if (marks.length) {
      words.push("Check-ins at " + marks.map(at).join(" and "));
    } else {
      words.push("No check-ins");
    }
    if (spans.length) words.push("quiet from " + clockWords(cfg.quiet_start) + " to " + clockWords(cfg.quiet_end));
    if (looks.length) words.push(plural(looks.length, "daytime heads-up"));
    if (evening) words.push("a night-before heads-up at " + at(evening));
    return h(
      "div",
      { className: "hq-pro-ribbon" },
      h(
        "div",
        { className: "hq-pro-ribbon-track", role: "img", "aria-label": words.join(", ") + "." },
        spans.map(function (span, idx) {
          return h("span", { key: "q" + idx, className: "hq-pro-ribbon-quiet", style: { left: pct(span[0]), width: pct(span[1] - span[0]) } });
        }),
        looks.map(function (hour) {
          return h("span", { key: "l" + hour, className: "hq-pro-ribbon-tick", style: { left: pct(hour * 60) } });
        }),
        marks.map(function (mark) {
          return h("span", { key: mark.id, className: cx("hq-pro-ribbon-dot", mark.clash && "is-warn"), style: { left: pct(mark.at) } });
        }),
        evening
          ? h("span", { key: "evening", className: cx("hq-pro-ribbon-tick", evening.clash && "is-warn"), style: { left: pct(evening.at) } })
          : null
      ),
      h(
        "div",
        { className: "hq-pro-ribbon-hours", "aria-hidden": "true" },
        ["12a", "6a", "12p", "6p", "12a"].map(function (label, idx) { return h("span", { key: idx }, label); })
      ),
      h(
        "div",
        { className: "hq-pro-legend", "aria-hidden": "true" },
        h("span", null, h("i", { className: "hq-pro-ribbon-dot" }), "Check-in"),
        h("span", null, h("i", { className: "hq-pro-ribbon-tick" }), "Heads-up"),
        h("span", null, h("i", { className: "hq-pro-ribbon-quiet" }), "Quiet hours")
      ),
      // [proactivity-080] One sentence for a clash, the same on every screen.
      clashes.length
        ? h(
            "p",
            { className: "hq-pro-warn" },
            h(Icon, { name: "warning", size: 14 }),
            quietOverlapWords(marks, evening, at)
          )
        : null
    );
  }

  function presetFor(cfg) {
    const looks = Number(cfg.live_radar_hours || 0);
    const match = PRESETS.filter(function (preset) {
      return (
        morningOn(cfg) === preset.patch.morning_checkin &&
        !!cfg.midday_checkin === preset.patch.midday_checkin &&
        looks === preset.patch.live_radar_hours &&
        eveningOn(cfg) === preset.patch.evening_lookahead
      );
    })[0];
    return match ? match.id : null;
  }

  // Words of your own, saved when you stop typing or leave the box.
  function NoteField({ label, placeholder, value, starters, onSoon, onNow }) {
    const [text, setText] = useState(value || "");
    const ref = useRef(null);
    const focused = useRef(false);
    useEffect(function () { if (!focused.current) setText(value || ""); }, [value]);
    useEffect(
      function () {
        const el = ref.current;
        if (!el || !el.style) return;
        el.style.height = "auto";
        if (el.scrollHeight) el.style.height = el.scrollHeight + "px";
      },
      [text]
    );
    const tidy = function (raw) {
      return String(raw || "").replace(/[ \t]+/g, " ").replace(/\s*\n\s*/g, "\n").trim();
    };
    const left = starters.filter(function (starter) { return text.toLowerCase().indexOf(starter.toLowerCase()) === -1; });
    return h(
      "div",
      { className: "hq-pro-field is-padded" },
      h("div", { className: "hq-pro-label" }, label),
      h("textarea", {
        ref: ref,
        className: "hq-pro-textarea",
        rows: 2,
        maxLength: 600,
        value: text,
        "aria-label": label,
        placeholder: placeholder,
        onFocus: function () { focused.current = true; },
        onChange: function (e) {
          setText(e.target.value);
          onSoon(e.target.value);
        },
        onBlur: function () {
          focused.current = false;
          const clean = tidy(text);
          if (clean !== text) setText(clean);
          onNow(clean);
        },
      }),
      left.length
        ? h(
            "div",
            { className: "hq-pro-starters" },
            left.map(function (starter) {
              return h(
                "button",
                {
                  key: starter,
                  type: "button",
                  className: "hq-pro-starter",
                  onClick: function () {
                    const base = tidy(text).replace(/[.,;]+$/, "");
                    const next = (base ? base + ", " + lowerSentence(starter) : starter).slice(0, 600);
                    setText(next);
                    onNow(next);
                  },
                },
                h(Icon, { name: "plus", size: 12 }),
                starter
              );
            })
          )
        : null
    );
  }

  // Several of a few: each pill is on or off by itself.
  function ToggleChips({ label, options, values, onToggle }) {
    return h(
      "div",
      { className: "hq-pro-chips is-small", role: "group", "aria-label": label },
      options.map(function (opt) {
        const on = values.indexOf(opt[0]) !== -1;
        return h(
          "button",
          {
            key: opt[0],
            type: "button",
            "aria-pressed": on,
            className: cx("hq-pro-chip", on && "is-on"),
            onClick: function () { onToggle(opt[0], !on); },
          },
          on ? h(Icon, { name: "check", size: 13 }) : null,
          h("span", { className: "hq-pro-chip-label" }, opt[1])
        );
      })
    );
  }

  // Teammate bots whose news the check-in sums up: names as pills, one box to add another.
  function BotList({ bots, onChange, main }) {
    const [text, setText] = useState("");
    const add = function () {
      const names = text.split(",").map(function (name) { return name.trim().toLowerCase(); }).filter(Boolean);
      if (names.length === 0) return;
      const next = bots.slice();
      names.forEach(function (name) { if (next.indexOf(name) === -1 && next.length < 12) next.push(name); });
      setText("");
      if (next.length !== bots.length) onChange(next);
    };
    return h(
      "div",
      { className: "hq-pro-field is-padded" },
      h(
        "div",
        { className: "hq-pro-label" },
        main ? "Only read these teammate bots" : "Teammate bots to read",
        h("span", { className: "hq-pro-label-hint" }, main ? "Optional. Leave empty and it reads them all." : "Optional. Their news joins this bot's check-ins.")
      ),
      bots.length
        ? h(
            "div",
            { className: "hq-pro-chips is-small" },
            bots.map(function (name) {
              return h(
                "span",
                { key: name, className: "hq-pro-datechip" },
                h("span", null, name),
                h(
                  "button",
                  {
                    type: "button",
                    className: "hq-pro-datechip-x",
                    "aria-label": "Remove " + name,
                    onClick: function () { onChange(bots.filter(function (bot) { return bot !== name; })); },
                  },
                  h(Icon, { name: "x", size: 12 })
                )
              );
            })
          )
        : null,
      h(
        "div",
        { className: "hq-pro-addline" },
        h(TextInput, {
          value: text,
          "aria-label": "A teammate bot's name",
          placeholder: "otto, wren",
          autoCapitalize: "none",
          autoCorrect: "off",
          spellCheck: false,
          onChange: function (e) { setText(e.target.value); },
          onKeyDown: function (e) {
            if (e.key === "Enter") {
              e.preventDefault();
              add();
            }
          },
        }),
        h(Btn, { kind: "soft", disabled: !text.trim(), onClick: add }, "Add")
      )
    );
  }

  function differs(cfg, keys) {
    return keys.some(function (key) {
      return cfg[key] !== undefined && cfg[key] !== DEFAULTS[key];
    });
  }

  // What the "Your other bots" row says: who is read, in plain words.
  function otherBotsWords(overview, cfg, picked) {
    const lead = "What they reported that you have not answered, and their tasks waiting on you, so you hear it once, here.";
    if (cfg.watch_all_bots === false && picked.length === 0) return lead;
    const names = Array.isArray(overview.teammates) ? overview.teammates : [];
    if (names.length === 0) return lead + " No other bots found yet.";
    const shown = names.slice(0, 4).join(", ") + (names.length > 4 ? " and " + (names.length - 4) + " more" : "");
    return lead + " Reading " + names.length + ": " + shown + ".";
  }

  function SettingsTab({ overview, app }) {
    const [open, setOpen] = useState(null);
    const st = overview.status;
    const cfg = st.settings || {};
    const morning = morningOn(cfg);
    const looks = Number(cfg.live_radar_hours || 0);
    const appsOn = cfg.scout_tools_enabled !== false;
    const place = cfg.finds_go_to || "chat";
    const off = cfg.disabled_categories || [];
    const programs = cfg.cli_read_programs || [];
    const bots = Array.isArray(cfg.watch_bots) ? cfg.watch_bots : [];
    const kindsOn = Object.keys(CATEGORIES).length - off.filter(function (cat) { return !!CATEGORIES[cat]; }).length;
    const days = Math.max(1, Math.min(14, Math.round(Number(cfg.scan_lookback_hours || 72) / 24)));

    const toggle = function (key, label, sub, group, extra) {
      const more = extra || {};
      const checked = more.checked !== undefined ? more.checked : !!cfg[key];
      return h(
        Row,
        { key: key, icon: more.icon, tone: more.tone, title: label, sub: sub, below: more.below, className: more.className },
        h(Switch, {
          label: label,
          checked: checked,
          disabled: !!more.disabled,
          busy: app.isPending("setting:" + key),
          onChange: function (on) { app.set(key, !!on, group); },
        })
      );
    };
    const stepper = function (key, label, sub, min, max, group, extra) {
      const more = extra || {};
      return h(
        Row,
        { key: key, icon: more.icon, tone: more.tone, title: label, sub: sub },
        h(Stepper, {
          label: label,
          min: min,
          max: max,
          zeroWord: more.zeroWord,
          value: more.value !== undefined ? more.value : cfg[key],
          onChange: function (next) { app.setSoon(key, more.send ? more.send(next) : next, group, 450); },
        })
      );
    };
    const fold = function (id, icon, title, summary, changed, body) {
      const isOpen = open === id;
      return [
        h(Disclose, {
          key: id,
          icon: icon,
          tone: "grey",
          title: title,
          sub: summary,
          dot: changed,
          open: isOpen,
          onClick: function () { setOpen(isOpen ? null : id); },
        }),
        isOpen ? h("div", { key: id + ":body", className: "hq-pro-fold is-settings" }, body) : null,
      ];
    };

    // [proactivity-080] Speak Up: on posts check-ins and heads-ups, off keeps track quietly.
    // "Put Overdue Items First" (Advanced) is the same switch's stronger setting.
    const speaking = !keepsTrackOnly(cfg);
    const overdueFirst = String(cfg.autonomy_mode || "prep") === "full";
    const paused = pausedUntil(st);
    const nudgesHeld = looks > 0 && nudgesPaused(st);
    const note = placeNote(st);

    return h(
      "div",
      { className: "hq-pro-settings" },

      h(
        Group,
        {
          title: "Check-ins",
          saved: app.saved === "schedule" || app.saved === "speak",
          foot: "Times are on your Hermes clock" + (st.timezone ? " (" + st.timezone + ")" : "") + ".",
        },
        h(
          CardBox,
          null,
          h(
            Row,
            {
              icon: "bubble",
              tone: speaking ? "tint" : "grey",
              title: "Speak Up",
              sub: !speaking
                ? SPEAK_UP_OFF
                : paused
                  ? paused.words + ". It keeps track meanwhile."
                  : "Posts check-ins and heads-ups where you pick below.",
              below: speaking
                ? h(
                    "div",
                    { className: "hq-pro-inline" },
                    paused
                      ? h(Btn, { kind: "soft", busy: app.isPending("setting:paused_until"), onClick: app.resume }, "Resume")
                      : h(Btn, { kind: "soft", icon: "moon", busy: app.isPending("setting:paused_until"), onClick: app.pauseUntilTomorrow }, "Pause Until Tomorrow")
                  )
                : null,
            },
            h(Switch, {
              label: "Speak Up",
              checked: speaking,
              busy: app.isPending("setting:autonomy_mode"),
              onChange: function (on) { app.speakUp(!!on); },
            })
          )
        ),
        h(CardBox, { className: "is-padded" }, h(DayRibbon, { cfg: cfg })),
        h(
          "div",
          { className: "hq-pro-presets", role: "radiogroup", "aria-label": "How much it checks in" },
          PRESETS.map(function (preset) {
            const active = presetFor(cfg) === preset.id;
            return h(
              "button",
              {
                key: preset.id,
                type: "button",
                role: "radio",
                "aria-checked": active,
                className: cx("hq-pro-preset", active && "is-on"),
                onClick: function () { if (!active) app.setMany(preset.patch, "schedule", "preset"); },
              },
              h("span", { className: "hq-pro-preset-title" }, preset.label),
              h("span", { className: "hq-pro-preset-sub" }, preset.sub)
            );
          })
        ),
        h(
          CardBox,
          null,
          toggle("morning_checkin", "Morning check-in", "One short message, three things at most, with the work already done.", "schedule", {
            icon: "sunrise",
            tone: "orange",
            checked: morning,
            below: morning
              ? h(
                  "div",
                  { className: "hq-pro-inline" },
                  h(TimePick, {
                    label: "Morning check-in time",
                    value: morningTime(cfg),
                    onChange: function (next) { app.set("checkin_time", next, "schedule"); },
                  })
                )
              : null,
          }),
          morning
            ? toggle("morning_all_clear", "Say so on a quiet morning", "One line when nothing needs you, so you know it looked. Off: a quiet morning passes in silence.", "schedule", {
                icon: "check",
                tone: "green",
                checked: cfg.morning_all_clear !== false,
              })
            : null,
          toggle("midday_checkin", "Midday check-in", "Only speaks up if something new came in since morning.", "schedule", {
            icon: "sun",
            tone: "orange",
            below: cfg.midday_checkin
              ? h(
                  "div",
                  { className: "hq-pro-inline" },
                  h(TimePick, {
                    label: "Midday check-in time",
                    value: cfg.midday_time || "13:00",
                    onChange: function (next) { app.set("midday_time", next, "schedule"); },
                  })
                )
              : null,
          }),
          toggle("evening_lookahead", "Night-Before Heads-Up", "The evening before an active day. Silent unless travel, weather or an early plan needs a heads-up.", "schedule", {
            icon: "moon",
            tone: "ink",
            checked: eveningOn(cfg),
            below: eveningOn(cfg)
              ? h(
                  "div",
                  { className: "hq-pro-inline" },
                  h(TimePick, {
                    label: "Night-Before Heads-Up time",
                    value: cfg.evening_time || "20:30",
                    onChange: function (next) { app.set("evening_time", next, "schedule"); },
                  })
                )
              : null,
          }),
          h(Row, {
            icon: "radar",
            tone: nudgesHeld ? "orange" : "tint",
            title: "Daytime Heads-Ups",
            sub: !appsOn
              ? "Needs Connected apps, under What it may read."
              : nudgesHeld
                ? "Paused until tomorrow. Today's extra nudges are used."
                : "Looks quietly through the day. Silent unless something is urgent.",
            below: h(Chips, {
              small: true,
              label: "Daytime Heads-Ups",
              options: LOOKS,
              value: looks,
              onChange: function (next) { app.set("live_radar_hours", Number(next) || 0, "schedule"); },
            }),
          }),
          h(Row, {
            icon: "calendar",
            tone: "tint",
            title: "Active Days",
            sub: "For every check-in and heads-up.",
            below: h(Seg, {
              label: "Active Days",
              value: cfg.checkin_days === "weekdays" ? "weekdays" : "daily",
              options: [["daily", "Every day"], ["weekdays", "Weekdays"]],
              onChange: function (next) { app.set("checkin_days", next, "schedule"); },
            }),
          })
        )
      ),

      h(
        Group,
        { title: "Where it tells you", saved: app.saved === "place", foot: note },
        h(
          CardBox,
          null,
          h(RadioRows, {
            label: "Where it tells you",
            options: PLACES,
            value: place,
            onChange: function (next) { app.set("finds_go_to", next, "place"); },
            under: {
              chat: toggle("chat_lookup", "Look into it first", "For urgent things, the bot looks them up, reading only, before it messages you.", "place"),
            },
          })
        )
      ),

      h(
        Group,
        { title: "Quiet hours and limits", saved: app.saved === "quiet", foot: "In quiet hours the bot does not message you. What it finds stays for the next check-in." },
        h(
          CardBox,
          null,
          h(Row, {
            icon: "moon",
            tone: "ink",
            title: "Quiet hours",
            below: h(
              "div",
              { className: "hq-pro-inline" },
              h(TimePick, { label: "Quiet hours start", value: cfg.quiet_start || "22:00", onChange: function (next) { app.set("quiet_start", next, "quiet"); } }),
              h("span", { className: "hq-pro-to" }, "to"),
              h(TimePick, { label: "Quiet hours end", value: cfg.quiet_end || "08:00", onChange: function (next) { app.set("quiet_end", next, "quiet"); } })
            ),
          }),
          stepper("daily_message_budget", "Extra Nudges a Day", "Beyond scheduled check-ins", 0, 10, "quiet", { icon: "bubble", tone: "tint", zeroWord: "None" })
        )
      ),

      h(
        Group,
        { title: "What it may read", saved: app.saved === "read" },
        h(
          CardBox,
          null,
          toggle("scan_recent_chats", "Your chats with this bot", "Only your own one-to-one chats. Never group chats, scheduled jobs or helper agents.", "read", {
            icon: "bubble",
            tone: "tint",
          }),
          toggle("scout_tools_enabled", "Connected apps", "The calendar, mail, documents and chat apps this bot is connected to, so each task cites real dates.", "read", {
            icon: "apps",
            tone: "tint",
            checked: appsOn,
          }),
          toggle(
            "gbrain_enabled",
            "GBrain Knowledge Base",
            st.gbrain_available
              ? "Use GBrain for read-only background on people, companies and projects during check-ins."
              : "Install GBrain on the computer running Hermes. Open GBrain in HQ for setup instructions.",
            "read",
            {
              icon: "doc",
              tone: "tint",
              checked: !!cfg.gbrain_enabled,
              disabled: !st.gbrain_available && !cfg.gbrain_enabled,
            }
          ),
          overview.is_main_bot
            ? toggle("watch_all_bots", "Your other bots", otherBotsWords(overview, cfg, bots), "read", {
                icon: "list",
                tone: "tint",
                checked: cfg.watch_all_bots !== false,
              })
            : null
        ),
        h(Guarantee, {
          title: "Read-only, always",
          text: "Whatever you choose, it only reads and tells you. Nothing is sent to anyone else, booked, paid or changed.",
        })
      ),

      h(
        Group,
        { title: "In your own words", saved: app.saved === "words" },
        h(
          CardBox,
          null,
          h(NoteField, {
            label: "Watch for",
            placeholder: "Replies I owe people, anything with a date this week.",
            value: cfg.focus_note,
            starters: WATCH_FOR_STARTERS,
            onSoon: function (next) { app.setSoon("focus_note", next, "words", 1200); },
            onNow: function (next) { app.setSoon("focus_note", next, "words", 0); },
          }),
          h(NoteField, {
            label: "Leave alone",
            placeholder: "Family plans, passing ideas, routine updates.",
            value: cfg.skip_note,
            starters: LEAVE_ALONE_STARTERS,
            onSoon: function (next) { app.setSoon("skip_note", next, "words", 1200); },
            onNow: function (next) { app.setSoon("skip_note", next, "words", 0); },
          })
        )
      ),

      h(
        Group,
        { title: "Advanced", saved: app.saved === "advanced" },
        h(
          CardBox,
          null,
          fold(
            "speak",
            "bubble",
            "How it speaks up",
            overdueFirst ? "Overdue items first" : speaking ? "In the order things come" : "Speak Up is off",
            overdueFirst || differs(cfg, ["in_turn_enabled"]),
            [
              h(
                Row,
                {
                  key: "overdue",
                  title: "Put Overdue Items First",
                  sub: speaking ? "What is overdue jumps the line." : "Turn Speak Up on first.",
                },
                h(Switch, {
                  label: "Put Overdue Items First",
                  checked: overdueFirst,
                  disabled: !speaking,
                  busy: app.isPending("setting:autonomy_mode"),
                  onChange: function (on) { app.set("autonomy_mode", on ? "full" : "prep", "advanced"); },
                })
              ),
              toggle("in_turn_enabled", "Go one step further in chats", "The bot does the one obvious read-only check and tells you, instead of only suggesting it.", "advanced"),
            ]
          ),
          fold(
            "track",
            "list",
            "What it keeps track of",
            (cfg.loop_radar_enabled === false ? "Not keeping track" : "Keeping track") + " · " + kindsOn + " of " + Object.keys(CATEGORIES).length + " kinds suggested",
            differs(cfg, ["loop_radar_enabled", "pattern_detection_enabled"]) || off.length > 0,
            [
              toggle("loop_radar_enabled", "Keep track of what is left open", "Things you say you will do, things you are waiting on, and things the bot says it will come back to.", "advanced"),
              toggle("pattern_detection_enabled", "Notice requests you repeat", "After the same request three times, suggests making it a skill or a scheduled job.", "advanced"),
              h("div", { key: "kinds", className: "hq-pro-sublabel" }, "Kinds of suggestion to make"),
            ].concat(
              Object.keys(CATEGORIES).map(function (cat) {
                return h(
                  Row,
                  { key: cat, icon: CATEGORIES[cat].icon, tone: "grey", title: CATEGORIES[cat].label },
                  h(Switch, {
                    label: CATEGORIES[cat].label,
                    checked: off.indexOf(cat) === -1,
                    busy: app.isPending("setting:disabled_categories"),
                    onChange: function (on) {
                      const next = off.filter(function (c) { return c !== cat; });
                      if (!on) next.push(cat);
                      app.set("disabled_categories", next, "advanced");
                    },
                  })
                );
              })
            )
          ),
          fold(
            "looks",
            "magnifier",
            "Background looks",
            cfg.idle_sweep_enabled === false ? "Off" : "Every hour · gone quiet after " + plural(Number(cfg.stale_waiting_days || 3), "day"),
            differs(cfg, ["idle_sweep_enabled", "allow_llm_in_sweep", "stale_waiting_days", "scan_lookback_hours"]),
            [
              toggle("idle_sweep_enabled", "Look every hour", "Looks at what is due, overdue or has gone quiet. Free when nothing is new.", "advanced"),
              toggle("allow_llm_in_sweep", "Let a small model read new messages", "It catches what is left open. Off: fixed rules only, at no cost.", "advanced"),
              stepper("stale_waiting_days", "Days before something counts as gone quiet", null, 1, 30, "advanced"),
              stepper("scan_lookback_hours", "Days of chats to read the first time", null, 1, 14, "advanced", {
                value: days,
                send: function (next) { return next * 24; },
              }),
            ]
          ),
          fold(
            "limits",
            "gauge",
            "Daily limits",
            plural(Number(cfg.daily_offer_budget !== undefined ? cfg.daily_offer_budget : 6), "suggestion") + " · " +
              Number(cfg.daily_interrupt_budget !== undefined ? cfg.daily_interrupt_budget : 2) + " time-sensitive",
            differs(cfg, ["daily_offer_budget", "daily_interrupt_budget", "max_context_loops"]),
            [
              stepper("daily_offer_budget", "Suggestions a day", "The most it makes in a day.", 0, 30, "advanced", { zeroWord: "None" }),
              stepper("daily_interrupt_budget", "Time-sensitive ones a day", "The most it may flag as pressing.", 0, 10, "advanced", { zeroWord: "None" }),
              stepper("max_context_loops", "Open items mentioned per message", null, 0, 8, "advanced", { zeroWord: "None" }),
            ]
          ),
          fold(
            "tools",
            "terminal",
            "Tools and teammates",
            (cfg.cli_read_enabled ? "Reads mail and calendar directly" : "Through connected apps only") + " · " +
              (bots.length ? plural(bots.length, "teammate") : (overview.is_main_bot && cfg.watch_all_bots !== false ? "all teammates" : "no teammates")),
            differs(cfg, ["cli_read_enabled"]) || bots.length > 0,
            [
              toggle("cli_read_enabled", "Read Mail and Calendar Directly", "Off unless you turn it on. During check-ins, read-only lookups with the command-line tools you pick. No general shell is opened.", "advanced", {
                below: cfg.cli_read_enabled
                  ? h(ToggleChips, {
                      label: "Command-line tools it may read with",
                      options: CLI_PROGRAMS,
                      values: programs,
                      onToggle: function (prog, on) {
                        const next = programs.filter(function (p) { return p !== prog; });
                        if (on) next.push(prog);
                        app.set("cli_read_programs", next, "advanced");
                      },
                    })
                  : null,
              }),
              h(BotList, { key: "bots", bots: bots, main: !!overview.is_main_bot, onChange: function (next) { app.set("watch_bots", next, "advanced"); } }),
            ]
          )
        )
      ),

      h("p", { className: "hq-pro-foot is-center" }, "For this bot only · Proactivity (Beta) " + (st.version || ""))
    );
  }

  // ---- The page -----------------------------------------------------------------------------

  function tabIds() {
    return tabList().map(function (entry) { return entry[0]; });
  }
  const TAB_KEY = "hq-pro-tab";
  const WIDE_FROM = 860;

  // The tab to open on: the one in the address, else the one last used in this visit.
  function readTab() {
    try {
      const fromHash = String((WIN && WIN.location && WIN.location.hash) || "").replace(/^#/, "");
      if (tabIds().indexOf(fromHash) !== -1) return fromHash;
    } catch (_err) {
      /* no address to read */
    }
    try {
      const kept = WIN && WIN.sessionStorage ? WIN.sessionStorage.getItem(TAB_KEY) : null;
      if (tabIds().indexOf(kept) !== -1) return kept;
    } catch (_err) {
      /* storage is off */
    }
    return "today";
  }

  function rememberTab(id) {
    try {
      WIN.sessionStorage.setItem(TAB_KEY, id);
    } catch (_err) {
      /* storage is off */
    }
    try {
      // A host that finds its pages by the address ("#/plugins/…") keeps its address.
      if (String(WIN.location.hash || "").indexOf("#/") === 0) return;
      if (WIN.history && WIN.history.replaceState) WIN.history.replaceState(null, "", "#" + id);
    } catch (_err) {
      /* no address to write */
    }
  }

  // Whether this bot has anything from an earlier time Proactivity was on.
  function hasPast(overview) {
    const some = function (list) { return Array.isArray(list) && list.length > 0; };
    return (
      some(overview.loops) || some(overview.watches) || some(overview.pending_offers) || some(overview.recent_offers) ||
      some(overview.checkins) || some(overview.taste) || some(overview.audit)
    );
  }

  function ProactivityPage() {
    const [overview, setOverview] = useState(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState(null);
    const [tab, setTabState] = useState(readTab);
    const [checking, setChecking] = useState(false);
    const [pending, setPending] = useState(function () { return new Set(); });
    const [sheet, setSheet] = useState(null);
    const [menu, setMenu] = useState(null);
    const [snack, setSnack] = useState(null);
    const [saved, setSaved] = useState(null);
    const [wide, setWide] = useState(function () { return !!WIN && Number(WIN.innerWidth || 0) >= WIDE_FROM + 32; });

    const pageRef = useRef(null);
    const ovRef = useRef(null);
    const timers = useRef({ snack: null, saved: null });
    const snackRef = useRef(null);
    const pendingCounts = useRef({});
    const heldCommits = useRef([]);
    const waiting = useRef({});
    const inflight = useRef(0);
    const alive = useRef(true);
    const opener = useRef(null);
    const loudMode = useRef("prep");
    const noUnhide = useRef(false);

    // Everything below reads the page through refs and setters only, so a function made on one
    // draw of the page still does the right thing when a timer or a late answer calls it.

    const putOverview = function (next) {
      ovRef.current = next;
      setOverview(next);
    };
    const changeOverview = function (fn) {
      if (!ovRef.current) return;
      putOverview(fn(ovRef.current));
    };

    const mark = function (key, on) {
      const counts = pendingCounts.current;
      const nextCount = Math.max(0, (counts[key] || 0) + (on ? 1 : -1));
      if (nextCount === 0) delete counts[key];
      else counts[key] = nextCount;
      setPending(function (prev) {
        const hasKey = prev.has(key);
        if ((nextCount > 0) === hasKey) return prev;
        const next = new Set(prev);
        if (nextCount > 0) next.add(key);
        else next.delete(key);
        return next;
      });
    };

    const flushHeldCommits = function () {
      const list = heldCommits.current.splice(0, heldCommits.current.length);
      list.forEach(function (entry) {
        if (!entry.done) {
          entry.done = true;
          entry.commit();
        }
      });
    };

    const armSnackTimer = function (entry, ms) {
      if (timers.current.snack) clearTimeout(timers.current.snack);
      timers.current.snack = setTimeout(function () {
        timers.current.snack = null;
        if (snackRef.current !== entry) return;
        snackRef.current = null;
        setSnack(null);
        if (entry.commit && !entry.done) {
          entry.done = true;
          const idx = heldCommits.current.indexOf(entry);
          if (idx !== -1) heldCommits.current.splice(idx, 1);
          entry.commit();
        }
      }, ms);
    };

    const notify = function (message, opts) {
      const more = opts || {};
      if (timers.current.snack) {
        clearTimeout(timers.current.snack);
        timers.current.snack = null;
      }
      // If a previous undoable response was waiting on its timer, commit it before replacing the bar.
      if (snackRef.current && snackRef.current.commit && !snackRef.current.done) {
        const prev = snackRef.current;
        prev.done = true;
        const idx = heldCommits.current.indexOf(prev);
        if (idx !== -1) heldCommits.current.splice(idx, 1);
        prev.commit();
      }
      const duration = more.undo || more.action ? 5000 : 3600;
      const entry = { message: message, tone: more.tone || "ok", undo: more.undo || null, action: more.action || null, commit: more.commit || null, done: false, duration: duration };
      if (entry.commit) heldCommits.current.push(entry);
      snackRef.current = entry;
      setSnack(entry);
      armSnackTimer(entry, duration);
    };

    const holdSnack = function (paused) {
      const entry = snackRef.current;
      if (!entry) return;
      if (paused) {
        if (timers.current.snack) {
          clearTimeout(timers.current.snack);
          timers.current.snack = null;
        }
      } else {
        armSnackTimer(entry, entry.undo ? 3000 : 2000);
      }
    };

    const flashSaved = function (group) {
      if (timers.current.saved) clearTimeout(timers.current.saved);
      setSaved(group);
      timers.current.saved = setTimeout(function () { setSaved(null); }, 1500);
    };

    const request = function (path, method, payload) {
      if (!method) return SDK.fetchJSON(API + path);
      const options = { method: method };
      if (payload !== undefined) {
        options.headers = { "content-type": "application/json" };
        options.body = JSON.stringify(payload);
      }
      return SDK.fetchJSON(API + path, options);
    };

    // Settings picked here whose save has not gone out yet stay as picked across a refresh.
    const waitingValues = function () {
      const out = {};
      Object.keys(waiting.current).forEach(function (key) { out[key] = waiting.current[key].value; });
      return out;
    };
    const withWaiting = function (status) {
      return Object.assign({}, status, { settings: Object.assign({}, status.settings, waitingValues()) });
    };

    const load = function (silent) {
      if (!silent) setError(null);
      return request("/overview")
        .then(function (data) {
          if (!alive.current) return true;
          // Keep any offers currently in their 5-second Undo window hidden from background refreshes.
          const hiddenIds = new Set(heldCommits.current.filter(function (e) { return !e.done && e.offerId; }).map(function (e) { return e.offerId; }));
          const offers = hiddenIds.size > 0
            ? (data.pending_offers || []).filter(function (o) { return !hiddenIds.has(o.id); })
            : data.pending_offers;
          putOverview(Object.assign({}, data, { pending_offers: offers, status: withWaiting(data.status || {}) }));
          setLoading(false);
          setError(null);
          // A look started earlier, or from another screen, is still going: keep watching it.
          if (data && data.check && data.check.running) setChecking(true);
          return true;
        })
        .catch(function (err) {
          if (!alive.current) return false;
          // A refresh behind the scenes that fails leaves the page as it is.
          if (!silent || !ovRef.current) setError(errorText(err, "No answer from Hermes."));
          setLoading(false);
          return false;
        });
    };

    // One request for one control. Only that control waits for it.
    const act = function (key, path, method, payload, opts) {
      const more = opts || {};
      mark(key, true);
      if (more.optimistic) changeOverview(more.optimistic);
      return request(path, method, payload)
        .then(function (res) {
          const message = typeof more.done === "function" ? more.done(res) : more.done;
          if (message) notify(message, { undo: more.undo });
          return load(true).then(function () {
            mark(key, false);
            return res || true;
          });
        })
        .catch(function (err) {
          if (more.revert) changeOverview(more.revert);
          mark(key, false);
          notify(errorText(err, more.failed || "That didn't go through."), { tone: "error" });
          if (more.optimistic || more.revert) load(true);
          return false;
        });
    };

    // ---- Settings: shown at once, saved one key at a time, put back if the save fails ------

    const applySettings = function (patch) {
      changeOverview(function (ov) {
        const status = Object.assign({}, ov.status, { settings: Object.assign({}, ov.status.settings, patch) });
        return Object.assign({}, ov, { status: status });
      });
    };

    const saveSettings = function (patch, opts) {
      const more = opts || {};
      const keys = Object.keys(patch);
      const markKey = "setting:" + (more.key || keys[0]);
      const current = (ovRef.current && ovRef.current.status.settings) || {};
      const before = more.before || keys.reduce(function (out, key) { out[key] = current[key]; return out; }, {});
      if (!more.applied) applySettings(patch);
      mark(markKey, true);
      inflight.current += 1;
      return request("/settings", "PATCH", patch)
        .then(function (res) {
          inflight.current -= 1;
          mark(markKey, false);
          // Hermes answers with every setting. Take it once nothing else is on its way.
          if (res && res.status && inflight.current === 0) {
            changeOverview(function (ov) { return Object.assign({}, ov, { status: withWaiting(res.status) }); });
          }
          if (more.group) flashSaved(more.group);
          return true;
        })
        .catch(function (err) {
          inflight.current -= 1;
          mark(markKey, false);
          // Only put back keys that haven't been replaced by a newer pick while this request was in flight.
          const live = (ovRef.current && ovRef.current.status && ovRef.current.status.settings) || {};
          const restore = {};
          let any = false;
          keys.forEach(function (key) {
            if (live[key] === patch[key] && Object.prototype.hasOwnProperty.call(before, key)) {
              restore[key] = before[key];
              any = true;
            }
          });
          if (any) applySettings(restore);
          notify(errorText(err, "Couldn't save that. It is back the way it was."), { tone: "error" });
          if (inflight.current === 0) load(true);
          return false;
        });
    };

    const flushSetting = function (key) {
      const entry = waiting.current[key];
      if (!entry) return;
      if (entry.timer) clearTimeout(entry.timer);
      delete waiting.current[key];
      if (entry.value === entry.before) return;
      const patch = {};
      patch[key] = entry.value;
      const before = {};
      before[key] = entry.before;
      saveSettings(patch, { group: entry.group, before: before, applied: true });
    };

    // A stepper or a text box: shown at once, sent when the hand has stopped.
    const setSoon = function (key, value, group, ms) {
      let entry = waiting.current[key];
      if (!entry) {
        const current = ((ovRef.current && ovRef.current.status.settings) || {})[key];
        if (!ms && (current === value || (current === undefined && value === ""))) return;
        entry = waiting.current[key] = { timer: null, value: value, before: current, group: group };
      } else {
        if (entry.timer) clearTimeout(entry.timer);
        entry.value = value;
      }
      const patch = {};
      patch[key] = value;
      applySettings(patch);
      if (!ms) flushSetting(key);
      else entry.timer = setTimeout(function () { flushSetting(key); }, ms);
    };

    const app = {
      saved: saved,
      isPending: function (key) { return pending.has(key); },
      notify: notify,
      copied: function (ok) {
        if (ok) notify("Copied");
        else notify("Couldn't copy it. Select the text and copy it by hand.", { tone: "error" });
      },
      setTab: function (id) {
        setTabState(id);
        rememberTab(id);
      },

      openSheet: function (next) {
        opener.current = DOC ? DOC.activeElement : null;
        setMenu(null);
        setSheet(next);
      },
      closeSheet: function () {
        setSheet(null);
        const el = opener.current;
        opener.current = null;
        if (el && el.focus) {
          try { el.focus(); } catch (_err) { /* it is gone */ }
        }
      },
      openMenu: function (e, label, items, id) {
        const el = e && e.currentTarget ? e.currentTarget : null;
        let style = { top: 72, right: 16 };
        if (el && el.getBoundingClientRect && WIN) {
          const box = el.getBoundingClientRect();
          const vw = Number(WIN.innerWidth || 0);
          const vh = Number(WIN.innerHeight || 0);
          const room = items.length * 46 + 20;
          style = vh - box.bottom >= room || box.top < room ? { top: Math.round(box.bottom + 6) } : { bottom: Math.round(vh - box.top + 6) };
          if (box.left + box.width / 2 > vw / 2) style.right = Math.max(8, Math.round(vw - box.right));
          else style.left = Math.max(8, Math.round(box.left));
        }
        setMenu({ id: id || label, label: label, items: items, style: style, opener: el });
      },
      isMenuOpen: function (id) {
        return !!menu && menu.id === id;
      },

      // The switch at the top. The page waits for Hermes here, since everything on it changes.
      turn: function (on, extra) {
        const patch = Object.assign({}, extra || {}, { enabled: !!on });
        mark("head", true);
        return request("/settings", "PATCH", patch)
          .then(function (res) {
            if (res && res.status) changeOverview(function (ov) { return Object.assign({}, ov, { status: res.status }); });
            // [proactivity-080] Hermes starts one chat scan the moment it is turned on.
            if (on && res && res.first_scan_started) setChecking(true);
            return load(true).then(function () {
              mark("head", false);
              if (!on) {
                notify("Proactivity is off.");
                return true;
              }
              // [proactivity-080] Say when the first check-in comes, and offer one now.
              const next = ovRef.current ? nextCheckin(ovRef.current.status) : null;
              notify(next ? "First check-in " + lowerFirst(next.day) + " at " + next.time + "." : "Proactivity is on.", {
                action: { label: "Check In Now", run: function () { app.checkInNow(); } },
              });
              return true;
            });
          })
          .catch(function (err) {
            mark("head", false);
            notify(errorText(err, "Couldn't change that. Try again."), { tone: "error" });
            return false;
          });
      },

      set: function (key, value, group) {
        const patch = {};
        patch[key] = value;
        return saveSettings(patch, { group: group });
      },
      setMany: function (patch, group, key) {
        return saveSettings(patch, { group: group, key: key });
      },
      setSoon: setSoon,
      // [proactivity-080] Speak Up off keeps track quietly; on again puts back how it spoke before.
      speakUp: function (on) {
        const mode = String(((ovRef.current && ovRef.current.status.settings) || {}).autonomy_mode || "prep");
        if (mode !== "observe") loudMode.current = mode;
        return saveSettings({ autonomy_mode: on ? loudMode.current : "observe" }, { group: "speak" });
      },
      pauseUntilTomorrow: function () {
        return saveSettings({ paused_until: "tomorrow" }, { group: "speak" });
      },
      resume: function () {
        return saveSettings({ paused_until: "" }, { group: "speak" });
      },
      retrySchedule: function () {
        const st = ovRef.current.status;
        const trouble = scheduleTrouble(st);
        const job = trouble ? trouble.job : "morning";
        const patch = job === "midday"
          ? { midday_checkin: true }
          : job === "evening"
            ? { evening_lookahead: true }
            : job === "radar"
              ? { live_radar_hours: Number((st.settings || {}).live_radar_hours || 0) }
              : { morning_checkin: true };
        return saveSettings(patch, { key: "schedule", applied: true, before: {} }).then(function (ok) {
          if (ok) load(true);
          return ok;
        });
      },

      // Today: answers leave at once with a 5-second Undo window before recording on Hermes.
      respond: function (offer, action, hours) {
        const inChat = offer.delivered_to === "chat" && !!offer.said_at;
        const later = LATER.filter(function (choice) { return choice[0] === hours; })[0];
        const words = {
          accept: inChat ? "Thanks. It will bring up more like this." : "Marked done",
          edited_accept: "Copied and marked done",
          snooze: "Put off. Back " + lowerSentence(later ? later[1] : "Tomorrow") + ".",
          dismiss: inChat ? "Noted. It will bring up fewer like this." : "Dismissed",
        };
        const currentList = (ovRef.current && ovRef.current.pending_offers) || [];
        const atIndex = currentList.findIndex(function (other) { return other.id === offer.id; });
        const putBack = function () {
          changeOverview(function (ov) {
            const list = ov.pending_offers || [];
            if (list.some(function (other) { return other.id === offer.id; })) return ov;
            const next = list.slice();
            const pos = atIndex >= 0 ? Math.min(atIndex, next.length) : 0;
            next.splice(pos, 0, offer);
            return Object.assign({}, ov, { pending_offers: next });
          });
        };
        changeOverview(function (ov) {
          return Object.assign({}, ov, {
            pending_offers: (ov.pending_offers || []).filter(function (other) { return other.id !== offer.id; }),
          });
        });
        const send = function () {
          mark("offer:" + offer.id, true);
          return request("/offers/" + encodeURIComponent(offer.id) + "/respond", "POST", { action: action, snooze_hours: hours || 24 })
            .then(function () {
              return load(true).then(function () {
                mark("offer:" + offer.id, false);
                return true;
              });
            })
            .catch(function (err) {
              putBack();
              mark("offer:" + offer.id, false);
              notify(errorText(err, "That didn't go through. It is back on the list."), { tone: "error" });
              return false;
            });
        };
        notify(words[action] || "Saved", {
          undo: function () { putBack(); },
          commit: send,
        });
        if (snackRef.current) snackRef.current.offerId = offer.id;
        return Promise.resolve(true);
      },
      taskAction: function (card, action) {
        const start = action === "start";
        const path = "/tasks/" + encodeURIComponent(card.card_id) + "/";
        // [proactivity-080] A hide can be taken back for a little while. A Hermes without that
        // route answers 404 once; after that no Undo is offered.
        const unhide = function () {
          mark("task:" + card.card_id, true);
          return request(path + "unhide", "POST", {})
            .then(function () {
              return load(true).then(function () {
                mark("task:" + card.card_id, false);
                notify("Back on the list");
                return true;
              });
            })
            .catch(function (err) {
              mark("task:" + card.card_id, false);
              if (routeMissing(err)) {
                noUnhide.current = true;
                notify("This Hermes can't undo a hide. Allow the topic again in History.", { tone: "error" });
              } else {
                notify(errorText(err, "Couldn't undo that."), { tone: "error" });
              }
              return false;
            });
        };
        return act("task:" + card.card_id, path + (start ? "start" : "hide"), "POST", {}, {
          done: start ? "Marked started" : "Hidden · Fewer like this",
          undo: start || noUnhide.current ? null : unhide,
          failed: "Couldn't update that task.",
        });
      },
      checkInNow: function () {
        return act("checkin", "/checkin", "POST", {}, {
          done: "Check-in started. Look in this bot's chat.",
          failed: "Couldn't start the check-in.",
        });
      },
      lookNow: function () {
        mark("look", true);
        return request("/sweep", "POST", {})
          .then(function () {
            mark("look", false);
            setChecking(true);
          })
          .catch(function (err) {
            mark("look", false);
            notify(errorText(err, "Couldn't start scanning chats."), { tone: "error" });
          });
      },
      openPreview: function () {
        opener.current = DOC ? DOC.activeElement : null;
        mark("preview", true);
        return request("/packet/preview")
          .then(function (data) {
            mark("preview", false);
            setMenu(null);
            setSheet({ kind: "preview", data: data || {} });
          })
          .catch(function (err) {
            mark("preview", false);
            notify(errorText(err, "Couldn't load it."), { tone: "error" });
          });
      },

      // Open Items
      loopDone: function (lp) { return closeLoop(lp, "resolved", "Marked done", "Couldn't mark it done."); },
      loopDrop: function (lp) { return closeLoop(lp, "dropped", "Dropped", "Couldn't drop it."); },
      loopSnooze: function (lp, hours) {
        const later = LATER.filter(function (choice) { return choice[0] === hours; })[0];
        return act("loop:" + lp.id, loopPath(lp.id), "PATCH", { snooze_hours: hours }, {
          optimistic: editLoop(lp.id, { status: "snoozed" }),
          revert: editLoop(lp.id, { status: lp.status, snoozed_until: lp.snoozed_until }),
          done: "Put off. Back " + lowerSentence(later ? later[1] : "later"),
          undo: function () { restoreLoop(lp); },
          failed: "Couldn't put it off.",
        });
      },
      loopReopen: function (lp) {
        return act("loop:" + lp.id, loopPath(lp.id), "PATCH", { status: "open" }, {
          optimistic: editLoop(lp.id, { status: "open" }),
          revert: editLoop(lp.id, { status: lp.status, resolved_by: lp.resolved_by }),
          done: "Open again",
          failed: "Couldn't reopen it.",
        });
      },
      loopSave: function (lp, patch) {
        return act("loop:" + lp.id, loopPath(lp.id), "PATCH", patch, { done: "Saved", failed: "Couldn't save it." });
      },
      addLoop: function (payload) {
        return act("loop:new", "/loops", "POST", payload, {
          done: function (res) { return res && res.created === false ? "That one is already listed." : "Added"; },
          failed: "Couldn't add it.",
        });
      },
      addWatch: function (payload) {
        return act("watch:new", "/watches", "POST", payload, { done: "Now watching it", failed: "Couldn't add it." });
      },
      stopWatching: function (w) {
        return act("watch:" + w.id, "/watches/" + encodeURIComponent(w.id), "DELETE", undefined, {
          optimistic: function (ov) {
            return Object.assign({}, ov, { watches: (ov.watches || []).filter(function (other) { return other.id !== w.id; }) });
          },
          revert: function (ov) {
            const list = ov.watches || [];
            if (list.some(function (other) { return other.id === w.id; })) return ov;
            return Object.assign({}, ov, { watches: list.concat([w]) });
          },
          done: "Stopped watching",
          undo: function () {
            const cond = w.condition || {};
            const payload = { kind: w.kind, label: w.label, target: w.kind === "deadline" ? cond.at || w.target || "" : w.target || "" };
            if (cond.warn_hours !== undefined && cond.warn_hours !== null) payload.warn_hours = cond.warn_hours;
            if (cond.every_hours !== undefined && cond.every_hours !== null) payload.every_hours = cond.every_hours;
            if (w.cooldown_hours !== undefined && w.cooldown_hours !== null) payload.cooldown_hours = w.cooldown_hours;
            act("watch:new", "/watches", "POST", payload, { done: "Watching it again", failed: "Couldn't undo that." });
          },
          failed: "Couldn't stop watching it.",
        });
      },

      // History
      allowAgain: function (card) {
        if (card.topic) {
          return act("learn:" + card.key, "/taste/" + encodeURIComponent(card.topic.topic_key), "DELETE", undefined, {
            done: "Allowed again",
            failed: "Couldn't change that.",
          });
        }
        return act("learn:" + card.key, "/calibration/reset", "POST", { category: card.kind.category }, {
          done: "Allowed again",
          failed: "Couldn't change that.",
        });
      },
      forgetLearned: function () {
        return act("learn:all", "/calibration/reset", "POST", { category: null }, {
          done: "Forgotten. Everything is suggested as usual again.",
          failed: "Couldn't do that.",
        }).then(function (ok) {
          if (ok) setSheet(null);
          return ok;
        });
      },
    };

    function loopPath(id) {
      return "/loops/" + encodeURIComponent(id);
    }
    function editLoop(id, fields) {
      return function (ov) {
        return Object.assign({}, ov, {
          loops: (ov.loops || []).map(function (lp) { return lp.id === id ? Object.assign({}, lp, fields) : lp; }),
        });
      };
    }
    // Undo: back to open, or back to waiting for the day it was put off to.
    function restoreLoop(lp) {
      const until = lp.status === "snoozed" && lp.snoozed_until ? validDate(lp.snoozed_until) : null;
      const hours = until ? (until.getTime() - Date.now()) / 3600000 : 0;
      const payload = hours > 0.5 ? { snooze_hours: Math.round(hours * 10) / 10 } : { status: "open" };
      return act("loop:" + lp.id, loopPath(lp.id), "PATCH", payload, {
        optimistic: editLoop(lp.id, { status: lp.status }),
        done: lp.status === "snoozed" ? "Back as it was" : "Open again",
        failed: "Couldn't undo that.",
      });
    }
    function closeLoop(lp, status, done, failed) {
      return act("loop:" + lp.id, loopPath(lp.id), "PATCH", { status: status }, {
        optimistic: editLoop(lp.id, { status: status, resolved_by: "user" }),
        revert: editLoop(lp.id, { status: lp.status, resolved_by: lp.resolved_by }),
        done: done,
        undo: function () { restoreLoop(lp); },
        failed: failed,
      });
    }

    // ---- What runs by itself ----------------------------------------------------------------

    useEffect(function () {
      alive.current = true;
      load();
      const flushAll = function () {
        Object.keys(waiting.current).forEach(flushSetting);
        flushHeldCommits();
      };
      if (WIN && WIN.addEventListener) WIN.addEventListener("pagehide", flushAll);
      return function () {
        flushAll();
        alive.current = false;
        if (WIN && WIN.removeEventListener) WIN.removeEventListener("pagehide", flushAll);
        if (timers.current.snack) clearTimeout(timers.current.snack);
        if (timers.current.saved) clearTimeout(timers.current.saved);
      };
    }, []);

    // Two columns need room. The page is measured, not the window: HQ may show it in a narrow pane.
    useEffect(function () {
      const el = pageRef.current;
      const measure = function () {
        const width = el && el.clientWidth ? el.clientWidth : WIN ? Number(WIN.innerWidth || 0) - 32 : 0;
        setWide(width >= WIDE_FROM);
      };
      measure();
      if (el && typeof ResizeObserver !== "undefined") {
        const watcher = new ResizeObserver(measure);
        watcher.observe(el);
        return function () { watcher.disconnect(); };
      }
      if (WIN && WIN.addEventListener) {
        WIN.addEventListener("resize", measure);
        return function () { WIN.removeEventListener("resize", measure); };
      }
      return undefined;
    }, []);

    // A look runs on Hermes and can take a minute. The page asks how it is going instead of
    // holding one long request open, which a phone gives up on.
    useEffect(
      function () {
        if (!checking) return undefined;
        let stopped = false;
        let timer = null;
        let tries = 0;
        const finish = function (message, tone) {
          if (stopped) return;
          setChecking(false);
          if (message) notify(message, tone ? { tone: tone } : null);
          load(true);
        };
        const ask = function () {
          tries += 1;
          request("/sweep")
            .then(function (res) {
              if (stopped) return;
              const check = (res && res.check) || {};
              if (check.running && tries < 160) timer = setTimeout(ask, 1500);
              else if (check.running) finish("Still scanning chats. Come back in a minute.");
              else if (check.error) finish(String(check.error), "error");
              else finish(lookLine(check.result));
            })
            .catch(function () {
              if (stopped) return;
              if (tries < 160) timer = setTimeout(ask, 3000);
              else finish("Couldn't reach Hermes to ask how it went.", "error");
            });
        };
        timer = setTimeout(ask, 900);
        return function () {
          stopped = true;
          if (timer) clearTimeout(timer);
        };
      },
      [checking]
    );

    // A check-in is being written in the bot's chat: look again until it has finished.
    const running = !!overview && ((lastCheckin(overview) || {}).outcome === "running");
    useEffect(
      function () {
        if (!running) return undefined;
        let stopped = false;
        let timer = null;
        let tries = 0;
        const again = function () {
          if (stopped) return;
          tries += 1;
          load(true).then(function () {
            if (!stopped && tries < 45) timer = setTimeout(again, 4000);
          });
        };
        timer = setTimeout(again, 4000);
        return function () {
          stopped = true;
          if (timer) clearTimeout(timer);
        };
      },
      [running]
    );

    // ---- Drawing ----------------------------------------------------------------------------

    let body = null;
    let sheetNode = null;
    if (loading && !overview) {
      body = h(LoadingPage, null);
    } else if (!overview) {
      body = h(ErrorPage, {
        detail: error,
        onRetry: function () {
          setLoading(true);
          load();
        },
      });
    } else {
      const st = overview.status;
      const showTabs = !!st.enabled || hasPast(overview);
      const shown = showTabs && tabIds().indexOf(tab) !== -1 ? tab : "today";
      const finds = sortFinds(overview.pending_offers);
      const tasks = (overview.deck_tasks || []).filter(function (card) { return card.status === "pending"; }).length;
      const loopCounts = countLoops(overview.loops);
      const counts = st.enabled
        ? { today: { count: finds.waiting.length + tasks }, loops: { count: loopCounts.open, alert: loopCounts.overdue > 0 } }
        : { loops: { count: loopCounts.open } };
      const content =
        shown === "loops"
          ? h(OpenItemsTab, { overview: overview, checking: checking, wide: wide, app: app })
          : shown === "history"
            ? h(HistoryTab, { overview: overview, wide: wide, app: app })
            : shown === "settings"
              ? h(SettingsTab, { overview: overview, app: app })
              : h(TodayTab, { overview: overview, checking: checking, wide: wide, app: app });
      body = [
        h(TopBar, {
          key: "top",
          overview: overview,
          state: heroState(overview, checking),
          showTabs: showTabs,
          tab: shown,
          onTab: app.setTab,
          counts: counts,
          app: app,
        }),
        h(
          "div",
          showTabs
            ? { key: shown, id: "hq-pro-panel-" + shown, role: "tabpanel", "aria-labelledby": "hq-pro-tab-" + shown, className: "hq-pro-panel" }
            : { key: "welcome", className: "hq-pro-panel" },
          content
        ),
        // Inside Hermes HQ, one line says where the settings are (the off card already says it).
        inHQ() && (st.enabled || shown !== "today") ? h(HQSettingsLine, { key: "hq" }) : null,
      ];

      if (sheet) {
        if (sheet.kind === "schedule") sheetNode = h(ScheduleSheet, { overview: overview, checking: checking, app: app });
        else if (sheet.kind === "preview") sheetNode = h(PreviewSheet, { data: sheet.data, app: app });
        else if (sheet.kind === "trouble") sheetNode = h(TroubleSheet, { overview: overview, app: app });
        else if (sheet.kind === "addItem") sheetNode = h(AddItemSheet, { app: app });
        else if (sheet.kind === "addWatch") sheetNode = h(AddWatchSheet, { app: app });
        else if (sheet.kind === "forget") sheetNode = h(ForgetSheet, { app: app });
        else if (sheet.kind === "item") {
          const lp = (overview.loops || []).filter(function (other) { return other.id === sheet.id; })[0];
          if (lp) sheetNode = h(ItemSheet, { key: lp.id, lp: lp, app: app });
        }
      }
    }

    const closeMenu = function () {
      const el = menu && menu.opener;
      setMenu(null);
      if (el && el.focus) {
        try { el.focus(); } catch (_err) { /* it is gone */ }
      }
    };

    return h(
      "div",
      { className: "hq-pro-root" },
      h("div", { className: "hq-pro-page", ref: pageRef }, body),
      sheetNode,
      menu ? h(MenuLayer, { menu: menu, onClose: closeMenu }) : null,
      snack
        ? h(Snackbar, {
            snack: snack,
            onHold: holdSnack,
            onAction: function () {
              const current = snack;
              current.done = true;
              if (timers.current.snack) {
                clearTimeout(timers.current.snack);
                timers.current.snack = null;
              }
              snackRef.current = null;
              setSnack(null);
              if (current.action && current.action.run) current.action.run();
            },
            onUndo: function () {
              const current = snack;
              const undo = current.undo;
              current.done = true;
              const idx = heldCommits.current.indexOf(current);
              if (idx !== -1) heldCommits.current.splice(idx, 1);
              if (timers.current.snack) {
                clearTimeout(timers.current.snack);
                timers.current.snack = null;
              }
              snackRef.current = null;
              setSnack(null);
              if (undo) undo();
            },
          })
        : null
    );
  }

  window.__HERMES_PLUGINS__.register(PLUGIN_NAME, ProactivityPage);
})();
