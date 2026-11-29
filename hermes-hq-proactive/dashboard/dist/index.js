/* hermes-hq-proactive (Beta): the plugin's page.
 * Uses window.__HERMES_PLUGIN_SDK__ so the same file runs in Hermes Desktop and in the
 * Hermes HQ app (iPhone and Mac) with no build step.
 *
 * How the page is laid out (0.6.0-beta.2):
 *   - One short top row: the name, one line saying what happens next, and the switch.
 *   - Four tabs as one segmented control that always fits a phone.
 *   - Every tab is groups of plain rows on one card, the way a settings screen reads.
 *     No boxes inside boxes; a list comes before the form that adds to it.
 */
(function () {
  "use strict";

  const PLUGIN_NAME = "hermes-hq-proactive";
  const API = "/api/plugins/hermes-hq-proactive";
  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;

  const React = SDK.React;
  const h = React.createElement;
  const { useState, useEffect, useCallback, useMemo, useToast } = SDK.hooks;
  const { Badge, Button, Input, Label, Select, SelectOption, Toast } = SDK.components;
  const { isoTimeAgo } = SDK.utils;

  // The words the page uses. One name per thing, everywhere.
  const CATEGORY_LABELS = {
    next_step: "Next steps",
    follow_up: "Follow-ups",
    pre_event: "Getting ready for something",
    prepared_draft: "Things coming due",
    pattern_automation: "Requests you repeat",
    stale_check: "Things gone quiet",
  };

  const MODE_LABELS = {
    observe: "Keep track only",
    prep: "Keep track and speak up",
    full: "Speak up, overdue ones first",
  };

  const KIND_LABELS = {
    waiting_on: "Waiting on someone",
    follow_up: "To follow up",
    pre_event: "To get ready for",
    commitment: "Said I would",
  };

  const STATUS_LABELS = { open: "Open", snoozed: "Snoozed", resolved: "Done", dropped: "Dropped" };

  const CLOSED_BY = {
    user: "you",
    bot: "the bot",
    scan: "a check, which saw in your chats that it was done",
    task: "you, by adding it to Tasks",
    idea_dismissed: "you, by dismissing it in Tasks › Ideas",
    offer: "you, by marking its suggestion done",
    not_wanted: "you, by telling the bot you did not want it brought up",
  };

  // Where a find goes. The value is the setting's; the words are the choice as the page offers it.
  const PLACE_LABELS = {
    chat: "The bot messages me in its chat",
    ideas: "Make it a card in Tasks › Ideas",
    page: "Keep it on this page",
  };

  const WATCH_KINDS = {
    deadline: { label: "A date", target: "The date", hint: "2026-03-01, tomorrow, or by Friday" },
    file_change: { label: "A file changing", target: "The file's path", hint: "/Users/me/notes/release.md" },
    custom_timer: { label: "A regular look", target: "What to look at (optional)", hint: "The weekly numbers" },
  };

  const CHECKIN_DAY_LABELS = {
    daily: "Every day",
    weekdays: "Weekdays only",
  };

  const LIVE_RADAR_LABELS = {
    "0": "Off",
    "2": "Every 2 hours",
    "3": "Every 3 hours",
    "4": "Every 4 hours",
  };

  const CLI_PROGRAM_LABELS = {
    gh: "GitHub (gh)",
    gws: "Google Workspace (gws)",
    spark: "Spark Mail (spark)",
  };

  const CHECKIN_SLOT_LABELS = {
    morning: "Morning check-in",
    midday: "Midday check-in",
    manual: "Check-in you started",
    radar: "Daytime radar",
  };

  const CHECKIN_OUTCOME_LABELS = {
    said: { label: "Posted", tone: "success" },
    alerted: { label: "Alerted you", tone: "warning" },
    quiet: { label: "Nothing to say", tone: "secondary" },
    silent: { label: "Nothing to say", tone: "secondary" },
    running: { label: "Running", tone: "default" },
    timed_out: { label: "Timed out", tone: "secondary" },
  };

  const DECK_STATUS_LABELS = {
    pending: { label: "Waiting on you", tone: "default" },
    started: { label: "Started", tone: "success" },
    hidden: { label: "Hidden", tone: "secondary" },
    expired: { label: "Expired", tone: "secondary" },
  };

  const ACTIVITY_LABELS = {
    loop_captured: "Noted",
    loop_closed_by_scan: "Closed",
    offer_created: "Found",
    said_in_chat: "Messaged",
    live_radar_alert: "Live alert",
    offer_answered: "Answered",
    offer_closed: "Closed",
    offer_suppressed: "Held back",
    offer_blocked_safety: "Refused",
    fence_blocked_tool: "Stopped",
    settings_updated: "Settings",
    calibration_reset: "Reset",
    taste_reset: "Reset",
    sweep_completed: "Check",
    sweep_quiet: "Check",
    deck_offered: "Task cards",
    deck_task_started: "Started",
    deck_task_hidden: "Hidden",
    scout_started: "Check-in",
    checkin_started: "Check-in",
    checkin_finished: "Check-in",
    cli_read: "Read tool",
  };

  const BASIC_NUMBER_FIELDS = [
    ["daily_message_budget", "Most messages a day", 0, 10],
  ];

  const ADVANCED_NUMBER_FIELDS = [
    ["daily_offer_budget", "Most finds a day", 0, 30],
    ["daily_interrupt_budget", "Most Time-sensitive ones a day", 0, 10],
    ["stale_waiting_days", "Days with no news before a nudge", 1, 30],
    ["scan_lookback_hours", "Hours of chats to read the first time", 1, 336],
    ["max_context_loops", "Open items mentioned per message", 0, 8],
  ];

  const ALL_NUMBER_FIELDS = BASIC_NUMBER_FIELDS.concat(ADVANCED_NUMBER_FIELDS);

  const ADVANCED_SWITCHES = [
    ["loop_radar_enabled", "Keep track of what is left open", "Things you say you will do, things you are waiting on, and things the bot says it will come back to."],
    ["scan_recent_chats", "Read your recent chats", "Only your own one-to-one chats with this bot. Never group chats, scheduled jobs or helper agents."],
    ["idle_sweep_enabled", "Check every hour", "Looks at what is due, overdue or has gone quiet. Free when nothing is new."],
    ["allow_llm_in_sweep", "Let the check use a model", "A small model reads new chat messages and catches what is left open. Off: fixed rules only, at no cost."],
    ["chat_lookup", "Look into it before messaging me", "For urgent items, the bot looks things up first, reading only, before messaging you."],
    ["in_turn_enabled", "Go one step further in chats", "Asks the bot to do the one obvious read-only check and tell you, instead of only suggesting it."],
    ["pattern_detection_enabled", "Notice requests you repeat", "After the same multi-step request three times, suggests making it a skill or a scheduled job."],
  ];

  const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

  // What the 24-hour row counts: messages when finds are said in the chat, finds otherwise.
  function usageFor(st) {
    const b = st.budgets || {};
    if (st.inbox && st.inbox.to_chat && b.messages_limit_24h !== undefined) {
      return { label: "Messages in 24 hours", used: b.messages_used_24h, limit: b.messages_limit_24h };
    }
    return { label: "Found in 24 hours", used: b.offers_used_24h, limit: b.offers_limit_24h };
  }

  function ago(iso) {
    if (!iso) return "never";
    try {
      return isoTimeAgo ? isoTimeAgo(iso) : iso.slice(0, 16).replace("T", " ");
    } catch (_err) {
      return iso.slice(0, 10);
    }
  }

  // A date as the person reads it, on their own clock.
  // "2026-03-04" as "Wed, Mar 4". Read as a day on the calendar, not as a moment in UTC.
  function dayWords(day) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day || ""));
    if (!m) return "";
    const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    const words = { weekday: "short", month: "short", day: "numeric" };
    if (d.getFullYear() !== new Date().getFullYear()) words.year = "numeric";
    return d.toLocaleDateString(undefined, words);
  }

  function when(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
      return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
    } catch (_err) {
      return iso.slice(0, 10);
    }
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

  // "Today", "Yesterday", or "Thu, Nov 26": the heading over one day of activity.
  function dayHeading(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const day = function (x) { return new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime(); };
    const diff = Math.round((day(new Date()) - day(d)) / 86400000);
    if (diff === 0) return "Today";
    if (diff === 1) return "Yesterday";
    return d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
  }

  function timeOfDay(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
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

  function morningTime(cfg) {
    return cfg.checkin_time || (String(cfg.brief_hour !== undefined ? cfg.brief_hour : 8).padStart(2, "0") + ":00");
  }

  function morningOn(cfg) {
    return cfg.morning_checkin !== undefined ? !!cfg.morning_checkin : !!cfg.daily_brief_enabled;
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

  // The next scheduled check-in in words: { when: "Tomorrow, 8:00 AM", what: "Morning check-in" }.
  function nextCheckin(st) {
    const cfg = st.settings || {};
    const slots = [];
    if (morningOn(cfg) && st.brief_job !== "unavailable") {
      slots.push({ time: morningTime(cfg), weekdaysOnly: cfg.checkin_days === "weekdays", what: "Morning check-in" });
    }
    if (cfg.midday_checkin) {
      slots.push({ time: cfg.midday_time || "13:00", weekdaysOnly: true, what: "Midday check-in" });
    }
    if (slots.length === 0) return null;
    const pad = function (hm) { return String(hm).length === 4 ? "0" + hm : String(hm); };
    slots.sort(function (a, b) { return pad(a.time) < pad(b.time) ? -1 : 1; });
    const now = pad(st.local_time || "00:00");
    const today = hermesWeekday(st.timezone);
    for (let offset = 0; offset < 8; offset += 1) {
      const weekday = (today + offset) % 7;
      for (let i = 0; i < slots.length; i += 1) {
        const slot = slots[i];
        if (slot.weekdaysOnly && (weekday === 0 || weekday === 6)) continue;
        if (offset === 0 && pad(slot.time) <= now) continue;
        const dayName = offset === 0 ? "Today" : offset === 1 ? "Tomorrow" : WEEKDAYS[weekday];
        return { when: dayName + ", " + clockWords(slot.time), what: slot.what };
      }
    }
    return null;
  }

  // The one line under the name: what happens next.
  function headLine(st) {
    if (!st.enabled) return "Off. Nothing is read, noted or sent.";
    const next = nextCheckin(st);
    if (st.quiet_hours_active) {
      return next ? "Quiet hours now. Next check-in " + lowerFirst(next.when) + "." : "Quiet hours now.";
    }
    if (next) return "Next check-in " + lowerFirst(next.when) + ", in this bot's chat.";
    return "On. No check-in is scheduled.";
  }

  function lowerFirst(text) {
    return /^(Today|Tomorrow)/.test(text) ? text.charAt(0).toLowerCase() + text.slice(1) : text;
  }

  // "Checked: read 4 new messages…" reads better after "Last check 7m ago." without its first word.
  function checkWords(summary) {
    const text = String(summary || "").replace(/^Checked:\s*/i, "");
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
  }

  function checkLine(result) {
    if (!result) return "Checked.";
    if (result.ran === false) return result.reason || "The check did not run.";
    return result.summary || "Checked.";
  }

  // ---- Small pieces every tab is built from ------------------------------------------------

  function Chevron({ open }) {
    return h(
      "svg",
      { className: "hq-pro-chevron" + (open ? " is-open" : ""), viewBox: "0 0 12 12", "aria-hidden": "true" },
      h("path", { d: "M4.5 2.5 8 6l-3.5 3.5" })
    );
  }

  // A switch that reads and moves like the system's.
  function Switch({ checked, disabled, label, onChange }) {
    return h(
      "button",
      {
        type: "button",
        role: "switch",
        "aria-checked": !!checked,
        "aria-label": label,
        disabled: !!disabled,
        className: "hq-pro-switch" + (checked ? " is-on" : ""),
        onClick: function () { onChange(!checked); },
      },
      h("span", { className: "hq-pro-thumb" })
    );
  }

  // One row of choices that always fits the width: the page's tabs, and a list's filter.
  function Segmented({ options, value, onChange, label, small }) {
    return h(
      "div",
      { className: "hq-pro-seg" + (small ? " is-small" : ""), role: "tablist", "aria-label": label },
      options.map(function (opt) {
        const active = value === opt[0];
        return h(
          "button",
          {
            key: opt[0],
            type: "button",
            role: "tab",
            "aria-selected": active,
            className: "hq-pro-seg-item" + (active ? " is-active" : ""),
            onClick: function () { onChange(opt[0]); },
          },
          opt[1],
          opt[2] !== undefined ? h("span", { className: "hq-pro-seg-count" }, " " + opt[2]) : null
        );
      })
    );
  }

  // A titled group: a small heading, one card of rows, and an optional quiet line under it.
  function Group({ title, count, action, foot, children }) {
    return h(
      "section",
      { className: "hq-pro-group" },
      title || action
        ? h(
            "div",
            { className: "hq-pro-group-head" },
            h(
              "h2",
              { className: "hq-pro-group-title" },
              title,
              count !== undefined && count !== null ? h("span", { className: "hq-pro-count" }, " " + count) : null
            ),
            action || null
          )
        : null,
      children,
      foot ? h("p", { className: "hq-pro-foot" }, foot) : null
    );
  }

  function CardBox({ className, children }) {
    return h("div", { className: "hq-pro-card" + (className ? " " + className : "") }, children);
  }

  // A fact or a setting: words on the left, a value or a control on the right.
  function Row({ title, sub, children, stacked, indent }) {
    return h(
      "div",
      { className: "hq-pro-row" + (stacked ? " is-stacked" : "") + (indent ? " is-indent" : "") },
      h(
        "div",
        { className: "hq-pro-row-copy" },
        h("div", { className: "hq-pro-row-title" }, title),
        sub ? h("div", { className: "hq-pro-row-sub" }, sub) : null
      ),
      children !== undefined && children !== null ? h("div", { className: "hq-pro-row-ctl" }, children) : null
    );
  }

  // A short list of choices that sits at the end of a row.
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
      h("svg", { viewBox: "0 0 12 12", "aria-hidden": "true" }, h("path", { d: "M3 4.5 6 7.5l3-3" }))
    );
  }

  function TimeField({ value, label, onChange }) {
    return h("input", {
      type: "time",
      className: "hq-pro-time",
      "aria-label": label,
      value: value || "",
      onChange: function (e) { onChange(e.target.value); },
    });
  }

  function NumberField({ value, min, max, label, onChange }) {
    return h("input", {
      type: "number",
      inputMode: "numeric",
      className: "hq-pro-num",
      "aria-label": label,
      min: min,
      max: max,
      value: value === undefined || value === null ? "" : String(value),
      onChange: function (e) { onChange(e.target.value); },
    });
  }

  // The small line under a title: tags first, then plain facts as one run of text, so a
  // long line wraps like a sentence and never leaves a lone dot at the start of a row.
  function Meta({ tags, facts }) {
    const words = (facts || []).filter(Boolean).join(" · ");
    return h(
      "div",
      { className: "hq-pro-meta" },
      tags || null,
      words ? h("span", null, words) : null
    );
  }

  function Empty({ children }) {
    return h("p", { className: "hq-pro-empty" }, children);
  }

  // ---- Off ---------------------------------------------------------------------------------

  function OffExplainer({ saving, onEnable }) {
    const points = [
      ["Keeps track", "Notes what is left open in your own chats with this bot: what you said you would do, what you are waiting on, and what the bot said it would come back to. It closes them when the chat shows they got done."],
      ["Speaks up", "When something is due or has gone quiet, the bot looks into it and messages you in its chat with what it found. A short check-in is posted there each morning."],
      ["Only reads and suggests", "Nothing is sent, booked, paid, posted or deleted without you. What you keep turning down is suggested less."],
    ];
    return h(
      Group,
      {
        title: "What it does when it is on",
        foot: "While it is off, nothing is added to your chats, the bot has none of these tools, and no checks run.",
      },
      h(
        CardBox,
        null,
        points.map(function (point, idx) {
          return h(
            "div",
            { key: idx, className: "hq-pro-point" },
            h("span", { className: "hq-pro-point-mark", "aria-hidden": "true" }, String(idx + 1)),
            h(
              "div",
              { className: "hq-pro-row-copy" },
              h("div", { className: "hq-pro-row-title" }, point[0]),
              h("div", { className: "hq-pro-row-sub" }, point[1])
            )
          );
        }),
        h(
          "div",
          { className: "hq-pro-card-actions" },
          h(Button, { className: "hq-pro-wide", disabled: saving, onClick: onEnable }, saving ? "Turning on…" : "Turn On Proactivity (Beta)")
        )
      )
    );
  }

  // ---- Today -------------------------------------------------------------------------------

  // Where a find stands, in the one tag it gets.
  function findState(offer) {
    if (offer.delivered_to === "ideas") return { label: "In Tasks › Ideas", tone: "default" };
    if (offer.delivered_to === "chat") return { label: offer.said_at ? "Said in the bot's chat" : "Next message", tone: "default" };
    if (offer.delivered_to === "checkin") return { label: "Next check-in", tone: "default" };
    return null;
  }

  function findNote(offer) {
    if (offer.delivered_to === "ideas") {
      return "Open Tasks › Ideas in the app to act on this. Add puts it on your list; Add & Start has the bot do it.";
    }
    if (offer.delivered_to === "checkin") return "Saved for the next check-in in the bot's chat.";
    if (offer.delivered_to === "chat" && offer.said_at) {
      return "The bot messaged you about this " + ago(offer.said_at) + ". Saying whether it helped makes this kind come up more or less often.";
    }
    if (offer.delivered_to === "chat") return "The bot will look into this and message you at the next check.";
    return "Marking it done only records your answer. Nothing is sent or changed.";
  }

  function FindItem({ offer, busy, onRespond, onCopied }) {
    const inChat = offer.delivered_to === "chat";
    const said = inChat && !!offer.said_at;
    const elsewhere = inChat || offer.delivered_to === "ideas" || offer.delivered_to === "checkin";   // acted on somewhere else, so this page only reports it
    const state = findState(offer);
    return h(
      "div",
      { className: "hq-pro-item" },
      h("div", { className: "hq-pro-item-title" }, offer.title),
      h(Meta, {
        tags: [
          state ? h(Badge, { key: "state", tone: state.tone }, state.label) : null,
          offer.tier >= 2 ? h(Badge, { key: "tier", tone: "warning" }, "Time-sensitive") : null,
          offer.tier === 0 ? h(Badge, { key: "kept", tone: "secondary" }, "Kept for the check-in") : null,
        ],
        facts: [CATEGORY_LABELS[offer.category] || offer.category, ago(offer.created_at)],
      }),
      offer.summary ? h("p", { className: "hq-pro-text" }, offer.summary) : null,
      offer.draft_content ? h("pre", { className: "hq-pro-draft" }, offer.draft_content) : null,
      offer.suggested_action ? h("p", { className: "hq-pro-note" }, "Next: " + offer.suggested_action) : null,
      h("p", { className: "hq-pro-note" }, (offer.why ? "Why now: " + offer.why + " " : "") + findNote(offer)),
      h(
        "div",
        { className: "hq-pro-actions" },
        said
          ? h(Button, { size: "sm", disabled: busy, onClick: function () { onRespond(offer.id, "accept"); } }, "It Helped")
          : null,
        elsewhere
          ? null
          : h(Button, { size: "sm", disabled: busy, onClick: function () { onRespond(offer.id, "accept"); } }, "Mark Done"),
        !elsewhere && offer.draft_content
          ? h(
              Button,
              {
                size: "sm",
                outlined: true,
                disabled: busy,
                onClick: function () {
                  // The answer is recorded only once the draft is really on the clipboard.
                  copyText(offer.draft_content).then(function (copied) {
                    onCopied(copied);
                    if (copied) onRespond(offer.id, "edited_accept");
                  });
                },
              },
              "Copy Draft & Mark Done"
            )
          : null,
        elsewhere
          ? null
          : h(
              Button,
              { size: "sm", outlined: true, disabled: busy, onClick: function () { onRespond(offer.id, "snooze", 24); } },
              "Snooze a Day"
            ),
        h(
          Button,
          {
            size: "sm",
            outlined: true,
            destructive: true,
            className: "hq-pro-soft",
            disabled: busy,
            onClick: function () { onRespond(offer.id, "dismiss"); },
          },
          said ? "Not Helpful" : "Dismiss"
        )
      )
    );
  }

  function TodayTab({ overview, busy, checking, onRespond, onCheck, onScout, onCopied, onCardAction, onPreviewPacket }) {
    const [preview, setPreview] = useState(null);
    const [previewLoading, setPreviewLoading] = useState(false);

    const st = overview.status;
    const cfg = st.settings || {};
    const pending = overview.pending_offers || [];
    const checkins = overview.checkins || [];
    const deckTasks = overview.deck_tasks || [];
    const lastCheck = st.last_check;
    const next = nextCheckin(st);
    const usage = usageFor(st);
    const radarHours = Number(cfg.live_radar_hours || 0);

    const togglePreview = function () {
      if (preview !== null) {
        setPreview(null);
        return;
      }
      setPreviewLoading(true);
      onPreviewPacket().then(function (data) {
        setPreviewLoading(false);
        if (data) setPreview(data);
      });
    };

    const nextSub = !next
      ? st.brief_job === "unavailable" && morningOn(cfg)
        ? "The morning check-in could not be scheduled on this Hermes."
        : "Turn one on in Settings."
      : next.what + ", posted in this bot's chat." + (st.brief_job === "on" || next.what !== "Morning check-in" ? "" : " It is scheduled the next time Hermes starts.");

    return h(
      "div",
      { className: "hq-pro-tab" },
      h(
        Group,
        {
          foot: checking
            ? "Checking now. This can take a minute; you can leave this page."
            : lastCheck && lastCheck.summary
              ? "Last check " + ago(lastCheck.at) + ". " + checkWords(lastCheck.summary)
              : "No check has run yet.",
        },
        h(
          CardBox,
          null,
          h(
            Row,
            { title: "Next check-in", sub: nextSub },
            h("span", { className: "hq-pro-value" }, next ? next.when : "None")
          ),
          radarHours > 0
            ? h(
                Row,
                { title: "Daytime radar", sub: "Looks quietly and only messages you if something urgent comes up." },
                h("span", { className: "hq-pro-value" }, "Every " + radarHours + " hours")
              )
            : null,
          h(
            Row,
            { title: usage.label, sub: "Your limit is " + usage.limit + " a day." },
            h("span", { className: "hq-pro-value" }, usage.used + " of " + usage.limit)
          ),
          h(
            Row,
            { title: "Quiet hours", sub: st.quiet_hours_active ? "On now: the bot does not message you." : null },
            h("span", { className: "hq-pro-value" }, clockWords(cfg.quiet_start) + " – " + clockWords(cfg.quiet_end))
          ),
          h(
            "div",
            { className: "hq-pro-card-actions" },
            h(Button, { disabled: busy || checking, onClick: onScout }, "Check In Now"),
            h(Button, { outlined: true, disabled: busy || checking, onClick: onCheck }, checking ? "Checking…" : "Find New Items")
          ),
          h(
            "button",
            {
              type: "button",
              className: "hq-pro-disclose",
              "aria-expanded": preview !== null,
              disabled: previewLoading,
              onClick: togglePreview,
            },
            h("span", null, previewLoading ? "Loading…" : "What the next check-in will see"),
            h(Chevron, { open: preview !== null })
          ),
          preview !== null
            ? h(
                "div",
                { className: "hq-pro-reveal" },
                h("p", { className: "hq-pro-note" }, String(preview.chars || 0) + " characters, gathered on this Hermes. Nothing is sent by looking."),
                h("pre", { className: "hq-pro-draft hq-pro-preview" }, preview.text || preview.rendered || "Nothing queued right now.")
              )
            : null
        )
      ),
      h(
        Group,
        {
          title: "What it found",
          count: pending.length,
          foot: st.inbox && st.inbox.note ? st.inbox.note : "What it finds is listed here.",
        },
        h(
          CardBox,
          null,
          pending.length === 0
            ? h(Empty, null, "Nothing is waiting on you.")
            : pending.map(function (offer) {
                return h(FindItem, { key: offer.id, offer: offer, busy: busy, onRespond: onRespond, onCopied: onCopied });
              })
        )
      ),
      deckTasks.length > 0
        ? h(
            Group,
            {
              title: "Task cards",
              count: deckTasks.length,
              foot: "Ready-to-start suggestions offered during check-ins. Start runs them in chat; Hide teaches the bot to skip that topic.",
            },
            h(
              CardBox,
              null,
              deckTasks.slice(0, 10).map(function (card) {
                const badge = DECK_STATUS_LABELS[card.status] || { label: card.status, tone: "secondary" };
                return h(
                  "div",
                  { key: card.card_id, className: "hq-pro-item" },
                  h("div", { className: "hq-pro-item-title" }, card.title || card.card_id),
                  h(Meta, {
                    tags: h(Badge, { tone: badge.tone }, badge.label),
                    facts: [card.source, ago(card.created_at)],
                  }),
                  card.pitch ? h("p", { className: "hq-pro-text" }, card.pitch) : null,
                  card.status === "pending"
                    ? h(
                        "div",
                        { className: "hq-pro-actions" },
                        h(Button, { size: "sm", disabled: busy, onClick: function () { onCardAction(card.card_id, "start"); } }, "Mark Started"),
                        h(
                          Button,
                          {
                            size: "sm",
                            outlined: true,
                            destructive: true,
                            className: "hq-pro-soft",
                            disabled: busy,
                            onClick: function () { onCardAction(card.card_id, "hide"); },
                          },
                          "Hide"
                        )
                      )
                    : null
                );
              })
            )
          )
        : null,
      checkins.length > 0
        ? h(
            Group,
            { title: "Recent check-ins" },
            h(
              CardBox,
              null,
              checkins.slice(0, 5).map(function (ck) {
                const badge = CHECKIN_OUTCOME_LABELS[ck.outcome] || { label: ck.outcome || "Done", tone: "secondary" };
                const cardCount = (ck.card_ids || []).length;
                const facts = [ago(ck.started_at)];
                if (cardCount > 0) facts.push(cardCount + (cardCount === 1 ? " task card" : " task cards"));
                if (Number(ck.tool_calls || 0) > 0) facts.push(ck.tool_calls + (Number(ck.tool_calls) === 1 ? " thing read" : " things read"));
                if (Number(ck.blocked_calls || 0) > 0) facts.push(ck.blocked_calls + " stopped");
                return h(
                  Row,
                  { key: ck.id, title: CHECKIN_SLOT_LABELS[ck.slot] || "Check-in", sub: facts.join(" · ") },
                  h(Badge, { tone: badge.tone }, badge.label)
                );
              })
            )
          )
        : null
    );
  }

  // ---- Open Items --------------------------------------------------------------------------

  function LoopItem({ lp, busy, onPatchLoop }) {
    const [editing, setEditing] = useState(false);
    const [title, setTitle] = useState(lp.title);
    const [kind, setKind] = useState(lp.kind);
    const [due, setDue] = useState("");
    const [dueTouched, setDueTouched] = useState(false);
    const [who, setWho] = useState(lp.counterparty || "");

    const closed = lp.status === "resolved" || lp.status === "dropped";
    const overdue = lp.status === "open" && lp.due_at && new Date(lp.due_at).getTime() < Date.now();
    const save = function (e) {
      e.preventDefault();
      if (!title.trim()) return;
      const patch = { title: title.trim(), kind: kind, counterparty: who.trim() };
      // The date is only sent when it was edited; an emptied field clears it.
      if (dueTouched) patch.due_at = due.trim();
      onPatchLoop(lp.id, patch).then(function (ok) {
        if (ok) setEditing(false);
      });
    };

    if (editing) {
      return h(
        "form",
        { className: "hq-pro-item", onSubmit: save },
        h(
          "div",
          { className: "hq-pro-form" },
          h(
            "div",
            { className: "hq-pro-field is-wide" },
            h(Label, null, "What is open"),
            h(Input, { value: title, onChange: function (e) { setTitle(e.target.value); } })
          ),
          h(
            "div",
            { className: "hq-pro-field" },
            h(Label, null, "Kind"),
            h(
              Select,
              { value: kind, onValueChange: setKind },
              Object.keys(KIND_LABELS).map(function (k) {
                return h(SelectOption, { key: k, value: k }, KIND_LABELS[k]);
              })
            )
          ),
          h(
            "div",
            { className: "hq-pro-field" },
            h(Label, null, lp.due_at ? "New date (now " + when(lp.due_at) + "; empty removes it)" : "Date (optional)"),
            h(Input, {
              value: due,
              placeholder: "tomorrow, by Friday, or 2026-03-01",
              onChange: function (e) { setDue(e.target.value); setDueTouched(true); },
            })
          ),
          h(
            "div",
            { className: "hq-pro-field" },
            h(Label, null, "With whom (optional)"),
            h(Input, { value: who, onChange: function (e) { setWho(e.target.value); } })
          )
        ),
        h(
          "div",
          { className: "hq-pro-actions" },
          h(Button, { size: "sm", type: "submit", disabled: busy || !title.trim() }, "Save"),
          lp.due_at
            ? h(
                Button,
                {
                  size: "sm",
                  type: "button",
                  outlined: true,
                  disabled: busy,
                  onClick: function () { setDue(""); setDueTouched(true); },
                },
                "Remove Date"
              )
            : null,
          h(Button, { size: "sm", type: "button", outlined: true, disabled: busy, onClick: function () { setEditing(false); } }, "Cancel")
        )
      );
    }

    return h(
      "div",
      { className: "hq-pro-item" },
      h("div", { className: "hq-pro-item-title" }, lp.title),
      h(Meta, {
        tags: [
          lp.status !== "open" ? h(Badge, { key: "status", tone: "secondary" }, STATUS_LABELS[lp.status] || lp.status) : null,
          lp.due_at
            ? h(Badge, { key: "due", tone: overdue ? "destructive" : "default" }, (overdue ? "Overdue · " : "Due ") + when(lp.due_at))
            : null,
          lp.owner === "bot" ? h(Badge, { key: "bot", tone: "default" }, "The bot said it would") : null,
        ],
        facts: [
          lp.owner === "bot" ? null : KIND_LABELS[lp.kind] || lp.kind,
          lp.counterparty ? "with " + lp.counterparty : null,
          ago(lp.updated_at),
        ],
      }),
      lp.detail && lp.detail !== lp.title ? h("p", { className: "hq-pro-text" }, lp.detail) : null,
      closed && lp.resolved_by
        ? h("p", { className: "hq-pro-note" }, "Closed by " + (CLOSED_BY[lp.resolved_by] || lp.resolved_by) + ".")
        : null,
      lp.status === "snoozed" && lp.snoozed_until
        ? h("p", { className: "hq-pro-note" }, "Comes back " + when(lp.snoozed_until) + ".")
        : null,
      lp.prep_artifact ? h("pre", { className: "hq-pro-draft" }, lp.prep_artifact) : null,
      h(
        "div",
        { className: "hq-pro-actions" },
        closed
          ? null
          : h(Button, { size: "sm", disabled: busy, onClick: function () { onPatchLoop(lp.id, { status: "resolved" }, "Marked done."); } }, "Mark Done"),
        lp.status === "open"
          ? h(Button, { size: "sm", outlined: true, disabled: busy, onClick: function () { onPatchLoop(lp.id, { snooze_hours: 48 }, "Snoozed for 2 days."); } }, "Snooze")
          : h(Button, { size: "sm", outlined: true, disabled: busy, onClick: function () { onPatchLoop(lp.id, { status: "open" }, "Open again."); } }, "Reopen"),
        closed
          ? null
          : h(Button, { size: "sm", outlined: true, disabled: busy, onClick: function () { setEditing(true); } }, "Edit"),
        closed
          ? null
          : h(
              Button,
              {
                size: "sm",
                outlined: true,
                destructive: true,
                className: "hq-pro-soft",
                disabled: busy,
                onClick: function () { onPatchLoop(lp.id, { status: "dropped" }, "Dropped. It is under Closed."); },
              },
              "Drop"
            )
      )
    );
  }

  function OpenItemsTab({ overview, busy, onAddLoop, onPatchLoop, onAddWatch, onDeleteWatch }) {
    const [filter, setFilter] = useState("open");
    const [adding, setAdding] = useState(false);
    const [title, setTitle] = useState("");
    const [kind, setKind] = useState("waiting_on");
    const [due, setDue] = useState("");
    const [counterparty, setCounterparty] = useState("");
    const [addingWatch, setAddingWatch] = useState(false);
    const [watchLabel, setWatchLabel] = useState("");
    const [watchKind, setWatchKind] = useState("deadline");
    const [watchTarget, setWatchTarget] = useState("");
    const [watchEvery, setWatchEvery] = useState("24");

    const all = overview.loops || [];
    // Done and Dropped are one list, "Closed"; each row still says which it is.
    const inFilter = function (lp) {
      if (filter === "closed") return lp.status === "resolved" || lp.status === "dropped";
      return lp.status === filter;
    };
    const loops = useMemo(function () { return all.filter(inFilter); }, [all, filter]);
    const counts = useMemo(
      function () {
        const out = { open: 0, snoozed: 0, closed: 0 };
        all.forEach(function (lp) {
          if (lp.status === "resolved" || lp.status === "dropped") out.closed += 1;
          else if (out[lp.status] !== undefined) out[lp.status] += 1;
        });
        return out;
      },
      [all]
    );
    const watches = overview.watches || [];
    const watchWords = WATCH_KINDS[watchKind] || WATCH_KINDS.deadline;

    const submitLoop = function (e) {
      e.preventDefault();
      if (!title.trim()) return;
      onAddLoop({ kind: kind, title: title.trim(), due_at: due.trim() || null, counterparty: counterparty.trim() }).then(function (ok) {
        if (ok) {
          setTitle("");
          setDue("");
          setCounterparty("");
          setAdding(false);
        }
      });
    };

    const submitWatch = function (e) {
      e.preventDefault();
      if (!watchLabel.trim()) return;
      const payload = { kind: watchKind, label: watchLabel.trim(), target: watchTarget.trim() };
      if (watchKind === "custom_timer") {
        const every = Number(watchEvery);
        if (!watchEvery.trim() || Number.isNaN(every) || every <= 0) return;
        payload.every_hours = every;
      }
      onAddWatch(payload).then(function (ok) {
        if (ok) {
          setWatchLabel("");
          setWatchTarget("");
          setAddingWatch(false);
        }
      });
    };

    const emptyWords = { open: "Nothing is open.", snoozed: "Nothing is snoozed.", closed: "Nothing has been closed yet." };

    return h(
      "div",
      { className: "hq-pro-tab" },
      h(
        Group,
        {
          title: "Open items",
          action: adding
            ? null
            : h(Button, { size: "sm", ghost: true, className: "hq-pro-head-btn", onClick: function () { setAdding(true); } }, "Add"),
          foot: "Most are picked up from your chats. They are kept apart from your task list.",
        },
        adding
          ? h(
              CardBox,
              null,
              h(
                "form",
                { onSubmit: submitLoop, className: "hq-pro-item" },
                h(
                  "div",
                  { className: "hq-pro-form" },
                  h(
                    "div",
                    { className: "hq-pro-field is-wide" },
                    h(Label, null, "What is open"),
                    h(Input, {
                      value: title,
                      placeholder: "Waiting on the shelving quote",
                      onChange: function (e) { setTitle(e.target.value); },
                    })
                  ),
                  h(
                    "div",
                    { className: "hq-pro-field" },
                    h(Label, null, "Kind"),
                    h(
                      Select,
                      { value: kind, onValueChange: setKind },
                      Object.keys(KIND_LABELS).map(function (k) {
                        return h(SelectOption, { key: k, value: k }, KIND_LABELS[k]);
                      })
                    )
                  ),
                  h(
                    "div",
                    { className: "hq-pro-field" },
                    h(Label, null, "Date (optional)"),
                    h(Input, {
                      value: due,
                      placeholder: "tomorrow, by Friday, or 2026-03-01",
                      onChange: function (e) { setDue(e.target.value); },
                    })
                  ),
                  h(
                    "div",
                    { className: "hq-pro-field" },
                    h(Label, null, "With whom (optional)"),
                    h(Input, {
                      value: counterparty,
                      placeholder: "A person, team or company",
                      onChange: function (e) { setCounterparty(e.target.value); },
                    })
                  )
                ),
                h(
                  "div",
                  { className: "hq-pro-actions" },
                  h(Button, { size: "sm", type: "submit", disabled: busy || !title.trim() }, "Add Item"),
                  h(Button, { size: "sm", type: "button", outlined: true, onClick: function () { setAdding(false); } }, "Cancel")
                )
              )
            )
          : null,
        h(Segmented, {
          small: true,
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
          CardBox,
          null,
          loops.length === 0
            ? h(Empty, null, emptyWords[filter] || "Nothing here.")
            : loops.map(function (lp) {
                return h(LoopItem, { key: lp.id + ":" + lp.updated_at, lp: lp, busy: busy, onPatchLoop: onPatchLoop });
              })
        )
      ),
      h(
        Group,
        {
          title: "Things to watch",
          count: watches.length,
          action: addingWatch
            ? null
            : h(Button, { size: "sm", ghost: true, className: "hq-pro-head-btn", onClick: function () { setAddingWatch(true); } }, "Add"),
          foot: "Looked at on each hourly check. A suggestion is made when the date nears, the file changes, or the time comes round.",
        },
        addingWatch
          ? h(
              CardBox,
              null,
              h(
                "form",
                { onSubmit: submitWatch, className: "hq-pro-item" },
                h(
                  "div",
                  { className: "hq-pro-form" },
                  h(
                    "div",
                    { className: "hq-pro-field is-wide" },
                    h(Label, null, "Name"),
                    h(Input, {
                      value: watchLabel,
                      placeholder: "Release freeze",
                      onChange: function (e) { setWatchLabel(e.target.value); },
                    })
                  ),
                  h(
                    "div",
                    { className: "hq-pro-field" },
                    h(Label, null, "Watch"),
                    h(
                      Select,
                      { value: watchKind, onValueChange: setWatchKind },
                      Object.keys(WATCH_KINDS).map(function (k) {
                        return h(SelectOption, { key: k, value: k }, WATCH_KINDS[k].label);
                      })
                    )
                  ),
                  h(
                    "div",
                    { className: "hq-pro-field" },
                    h(Label, null, watchWords.target),
                    h(Input, {
                      value: watchTarget,
                      placeholder: watchWords.hint,
                      onChange: function (e) { setWatchTarget(e.target.value); },
                    })
                  ),
                  watchKind === "custom_timer"
                    ? h(
                        "div",
                        { className: "hq-pro-field" },
                        h(Label, null, "Every how many hours"),
                        h(Input, {
                          type: "number",
                          min: 1,
                          max: 720,
                          value: watchEvery,
                          onChange: function (e) { setWatchEvery(e.target.value); },
                        })
                      )
                    : null
                ),
                h(
                  "div",
                  { className: "hq-pro-actions" },
                  h(Button, { size: "sm", type: "submit", disabled: busy || !watchLabel.trim() }, "Start Watching"),
                  h(Button, { size: "sm", type: "button", outlined: true, onClick: function () { setAddingWatch(false); } }, "Cancel")
                )
              )
            )
          : null,
        h(
          CardBox,
          null,
          watches.length === 0
            ? h(Empty, null, "Nothing is being watched.")
            : watches.map(function (w) {
                const facts = [(WATCH_KINDS[w.kind] || {}).label || w.kind];
                if (w.target) facts.push(dayWords(w.target) || w.target);
                if (w.last_triggered_at) facts.push("last raised " + ago(w.last_triggered_at));
                return h(
                  Row,
                  { key: w.id, title: w.label, sub: facts.join(" · ") },
                  h(
                    Button,
                    {
                      size: "sm",
                      outlined: true,
                      destructive: true,
                      className: "hq-pro-soft",
                      disabled: busy,
                      onClick: function () { onDeleteWatch(w.id); },
                    },
                    "Remove"
                  )
                );
              })
        )
      )
    );
  }

  // ---- History -----------------------------------------------------------------------------

  function learningLine(row) {
    const paused = row.auto_paused_until && new Date(row.auto_paused_until).getTime() > Date.now();
    if (paused) return "Paused until " + when(row.auto_paused_until) + ", after you dismissed three in a row.";
    if (Number(row.threshold) > 0.56) return "Suggested less often, because you turned some down. This eases off with time.";
    if (Number(row.threshold) < 0.54) return "Suggested a little more readily, because you took these up.";
    return "Suggested as usual.";
  }

  function tasteLine(row) {
    const sup = row.suppressed_until;
    if (sup && String(sup).indexOf("9999") === 0) {
      return "Skipped from now on, after you hid it three times.";
    }
    if (sup && new Date(sup).getTime() > Date.now()) {
      if (Number(row.hidden || 0) === 0 && Number(row.ignored || 0) > 0) {
        return "Cooling down briefly until " + when(sup) + " after going unanswered.";
      }
      return "Skipped until " + when(sup) + ", because you hid it.";
    }
    if (Number(row.started || 0) > 0 && Number(row.consecutive_hides || 0) === 0) {
      return "Prioritized, because you started this topic before.";
    }
    if (Number(row.ignored || 0) > 0) {
      return "Cooled off briefly after going unanswered.";
    }
    return "Suggested as usual.";
  }

  const ACTIVITY_FIRST = 12;

  function HistoryTab({ overview, busy, onResetCalibration, onAllowTopic }) {
    const [confirmReset, setConfirmReset] = useState(false);
    const [showAll, setShowAll] = useState(false);

    const tasteRows = overview.taste || [];
    const calibration = overview.calibration || [];
    const audit = overview.audit || [];
    const hasAnswers = function (row) {
      return Number(row.accepted || 0) + Number(row.edited || 0) + Number(row.snoozed || 0) + Number(row.dismissed || 0) +
        Number(row.ignored || 0) > 0 || learningLine(row) !== "Suggested as usual.";
    };
    const unanswered = calibration.filter(function (row) { return !hasAnswers(row); });
    const answered = calibration.filter(hasAnswers);
    const shown = showAll ? audit : audit.slice(0, ACTIVITY_FIRST);
    const nothingLearned = tasteRows.length === 0 && answered.length === 0;

    let lastDay = null;
    const activity = [];
    shown.forEach(function (entry) {
      const day = dayHeading(entry.at);
      if (day && day !== lastDay) {
        activity.push(h("div", { key: "day:" + day + ":" + entry.id, className: "hq-pro-day" }, day));
        lastDay = day;
      }
      const tag = ACTIVITY_LABELS[entry.event_type];
      activity.push(
        h(
          "div",
          { key: entry.id, className: "hq-pro-item is-tight" },
          h("div", { className: "hq-pro-text" }, entry.summary),
          h(Meta, {
            tags: tag ? h(Badge, { tone: entry.outcome === "blocked" ? "warning" : "secondary" }, tag) : null,
            facts: [
              timeOfDay(entry.at) || ago(entry.at),
              entry.tokens_used > 0 ? "used " + Number(entry.tokens_used).toLocaleString("en-US") + " tokens" : null,
            ],
          })
        )
      );
    });

    return h(
      "div",
      { className: "hq-pro-tab" },
      h(
        Group,
        {
          title: "What it has learned",
          action: nothingLearned || confirmReset
            ? null
            : h(
                Button,
                { size: "sm", ghost: true, className: "hq-pro-head-btn", disabled: busy, onClick: function () { setConfirmReset(true); } },
                "Start Over"
              ),
          foot: "Topics you start get surfaced again; topics you hide are skipped. One tap lets any topic back in.",
        },
        confirmReset
          ? h(
              CardBox,
              null,
              h(
                "div",
                { className: "hq-pro-item" },
                h("div", { className: "hq-pro-item-title" }, "Forget what it has learned?"),
                h("p", { className: "hq-pro-text" }, "Every kind of suggestion goes back to being made as usual. Your open items and settings stay."),
                h(
                  "div",
                  { className: "hq-pro-actions" },
                  h(
                    Button,
                    {
                      size: "sm",
                      destructive: true,
                      disabled: busy,
                      onClick: function () {
                        onResetCalibration(null);
                        setConfirmReset(false);
                      },
                    },
                    "Start Over"
                  ),
                  h(Button, { size: "sm", outlined: true, onClick: function () { setConfirmReset(false); } }, "Cancel")
                )
              )
            )
          : null,
        h(
          CardBox,
          null,
          nothingLearned ? h(Empty, null, "Nothing to learn from yet.") : null,
          tasteRows.map(function (row) {
            const sup = row.suppressed_until;
            const isPerm = sup && String(sup).indexOf("9999") === 0;
            const isPaused = sup && (isPerm || new Date(sup).getTime() > Date.now());
            return h(
              "div",
              { key: row.topic_key, className: "hq-pro-item" },
              h(
                "div",
                { className: "hq-pro-item-head" },
                h("div", { className: "hq-pro-item-title" }, row.label || row.topic_key),
                isPerm
                  ? h(Badge, { tone: "warning" }, "Hidden")
                  : isPaused
                    ? h(Badge, { tone: "warning" }, "Paused")
                    : Number(row.started || 0) > 0
                      ? h(Badge, { tone: "success" }, "Helpful")
                      : null
              ),
              h("p", { className: "hq-pro-text" }, tasteLine(row)),
              h(Meta, {
                facts: [
                  "Started: " + Number(row.started || 0),
                  "Hidden: " + Number(row.hidden || 0),
                  "Unanswered: " + Number(row.ignored || 0),
                ],
              }),
              isPaused
                ? h(
                    "div",
                    { className: "hq-pro-actions" },
                    h(Button, { size: "sm", outlined: true, disabled: busy, onClick: function () { onAllowTopic(row.topic_key); } }, "Allow Again")
                  )
                : null
            );
          }),
          tasteRows.length === 0
            ? answered.map(function (row) {
                const paused = row.auto_paused_until && new Date(row.auto_paused_until).getTime() > Date.now();
                const taken = Number(row.accepted || 0) + Number(row.edited || 0);
                return h(
                  "div",
                  { key: row.category, className: "hq-pro-item" },
                  h(
                    "div",
                    { className: "hq-pro-item-head" },
                    h("div", { className: "hq-pro-item-title" }, CATEGORY_LABELS[row.category] || row.category),
                    paused ? h(Badge, { tone: "warning" }, "Paused") : null
                  ),
                  h("p", { className: "hq-pro-text" }, learningLine(row)),
                  h(Meta, {
                    facts: [
                      "Taken up: " + taken,
                      "Snoozed: " + Number(row.snoozed || 0),
                      "Dismissed: " + Number(row.dismissed || 0),
                      "Never looked at: " + Number(row.ignored || 0),
                    ],
                  })
                );
              })
            : null,
          tasteRows.length === 0 && answered.length > 0 && unanswered.length > 0
            ? h(
                "p",
                { className: "hq-pro-empty is-left" },
                "Nothing yet for: " +
                  unanswered.map(function (row) { return CATEGORY_LABELS[row.category] || row.category; }).join(", ") + "."
              )
            : null
        )
      ),
      h(
        Group,
        { title: "Activity", foot: "What it noted, suggested, closed and stopped, and what each check cost." },
        h(
          CardBox,
          null,
          audit.length === 0 ? h(Empty, null, "Nothing yet.") : activity,
          audit.length > ACTIVITY_FIRST
            ? h(
                "button",
                { type: "button", className: "hq-pro-disclose", onClick: function () { setShowAll(!showAll); } },
                h("span", null, showAll ? "Show Fewer" : "Show All " + audit.length),
                h(Chevron, { open: showAll })
              )
            : null
        )
      )
    );
  }

  // ---- Settings ----------------------------------------------------------------------------

  // Whether the form differs from what is saved. A list is compared whatever its order.
  function settingsDiffer(draft, saved) {
    const flat = function (key, value) {
      if (key === "watch_bots" && typeof value === "string") {
        value = value.split(",").map(function (s) { return s.trim(); }).filter(Boolean);
      }
      if (Array.isArray(value)) return value.slice().sort().join(",");
      if (value === undefined || value === null) return "";
      return String(value).trim();
    };
    const keys = Object.keys(Object.assign({}, saved, draft));
    for (let i = 0; i < keys.length; i += 1) {
      if (flat(keys[i], draft[keys[i]]) !== flat(keys[i], saved[keys[i]])) return true;
    }
    return false;
  }

  function SettingsTab({ settings, timezone, version, busy, onSave, onInvalid }) {
    const [draft, setDraft] = useState(settings);
    const [showAdvanced, setShowAdvanced] = useState(false);

    useEffect(
      function () {
        setDraft(settings);
      },
      [settings]
    );

    const setField = function (k, v) {
      setDraft(function (prev) { return Object.assign({}, prev, { [k]: v }); });
    };

    const toggleCategory = function (cat, enabled) {
      const current = new Set(draft.disabled_categories || []);
      if (enabled) current.delete(cat);
      else current.add(cat);
      setField("disabled_categories", Array.from(current));
    };

    const toggleCliProgram = function (prog, enabled) {
      const current = new Set(draft.cli_read_programs || []);
      if (enabled) current.add(prog);
      else current.delete(prog);
      setField("cli_read_programs", Array.from(current));
    };

    // A number field holds what was typed. An empty or broken one stops the save instead of
    // becoming 0, which for "most suggestions a day" would silently turn everything off.
    const save = function () {
      const next = Object.assign({}, draft);
      for (let i = 0; i < ALL_NUMBER_FIELDS.length; i += 1) {
        const key = ALL_NUMBER_FIELDS[i][0];
        if (draft[key] === undefined) continue;
        const raw = String(draft[key] === null ? "" : draft[key]).trim();
        const num = Number(raw);
        if (raw === "" || Number.isNaN(num)) {
          onInvalid("Give a number for “" + ALL_NUMBER_FIELDS[i][1] + "”.");
          return;
        }
        next[key] = Math.max(ALL_NUMBER_FIELDS[i][2], Math.min(ALL_NUMBER_FIELDS[i][3], Math.round(num)));
      }
      if (typeof next.watch_bots === "string") {
        next.watch_bots = next.watch_bots
          .split(",")
          .map(function (s) { return s.trim(); })
          .filter(Boolean);
      }
      // Keep morning_checkin/daily_brief_enabled and brief_hour cleanly clamped/synced.
      if (next.morning_checkin !== undefined) {
        next.daily_brief_enabled = !!next.morning_checkin;
      }
      if (next.brief_hour !== undefined && next.brief_hour !== null && String(next.brief_hour).trim() !== "") {
        const bh = Number(String(next.brief_hour).trim());
        if (!Number.isNaN(bh)) {
          next.brief_hour = Math.max(0, Math.min(23, Math.round(bh)));
        }
      }
      if (next.live_radar_hours !== undefined && next.live_radar_hours !== null) {
        const rh = Number(String(next.live_radar_hours).trim());
        next.live_radar_hours = [0, 2, 3, 4].includes(rh) ? rh : 0;
      }
      onSave(next);
    };

    const morningChecked = morningOn(draft);
    const watchBotsText = Array.isArray(draft.watch_bots) ? draft.watch_bots.join(", ") : String(draft.watch_bots || "");
    const dirty = settingsDiffer(draft, settings);
    const numberRow = function (field) {
      return h(
        Row,
        { key: field[0], title: field[1] },
        h(NumberField, {
          label: field[1],
          min: field[2],
          max: field[3],
          value: draft[field[0]],
          onChange: function (v) { setField(field[0], v); },
        })
      );
    };

    return h(
      "div",
      { className: "hq-pro-tab" },
      h(
        Group,
        { title: "Check-ins", foot: "Times are on your Hermes clock (" + (timezone || "local") + ")." },
        h(
          CardBox,
          null,
          h(
            Row,
            {
              title: "Morning check-in",
              sub: "Posted in the bot's chat with ready-to-start task cards. Stays silent when nothing is timely.",
            },
            h(Switch, {
              label: "Morning check-in",
              checked: morningChecked,
              onChange: function (checked) {
                setField("morning_checkin", !!checked);
                setField("daily_brief_enabled", !!checked);
              },
            })
          ),
          morningChecked
            ? h(
                Row,
                { title: "Time", indent: true },
                h(TimeField, {
                  label: "Morning check-in time",
                  value: morningTime(draft),
                  onChange: function (v) { setField("checkin_time", v); },
                })
              )
            : null,
          morningChecked
            ? h(
                Row,
                { title: "Days", indent: true },
                h(Pick, {
                  label: "Morning check-in days",
                  value: draft.checkin_days || "daily",
                  onChange: function (v) { setField("checkin_days", v); },
                  options: Object.keys(CHECKIN_DAY_LABELS).map(function (k) { return [k, CHECKIN_DAY_LABELS[k]]; }),
                })
              )
            : null,
          h(
            Row,
            {
              title: "Midday check-in",
              sub: "Weekdays. A short one that only speaks up if something new arrived since morning.",
            },
            h(Switch, {
              label: "Midday check-in",
              checked: !!draft.midday_checkin,
              onChange: function (checked) { setField("midday_checkin", !!checked); },
            })
          ),
          draft.midday_checkin
            ? h(
                Row,
                { title: "Time", indent: true },
                h(TimeField, {
                  label: "Midday check-in time",
                  value: draft.midday_time || "13:00",
                  onChange: function (v) { setField("midday_time", v); },
                })
              )
            : null,
          h(
            Row,
            { title: "Daytime radar", sub: "Looks quietly through the day. Silent unless something is urgent." },
            h(Pick, {
              label: "Daytime radar",
              value: String(draft.live_radar_hours || 0),
              onChange: function (v) { setField("live_radar_hours", Number(v) || 0); },
              options: Object.keys(LIVE_RADAR_LABELS).map(function (k) { return [k, LIVE_RADAR_LABELS[k]]; }),
            })
          )
        )
      ),
      h(
        Group,
        {
          title: "Messages",
          foot: "In quiet hours the bot does not message you and the check uses no model; what it finds waits until after.",
        },
        h(
          CardBox,
          null,
          BASIC_NUMBER_FIELDS.map(numberRow),
          h(
            Row,
            { title: "Quiet hours start" },
            h(TimeField, { label: "Quiet hours start", value: draft.quiet_start, onChange: function (v) { setField("quiet_start", v); } })
          ),
          h(
            Row,
            { title: "Quiet hours end" },
            h(TimeField, { label: "Quiet hours end", value: draft.quiet_end, onChange: function (v) { setField("quiet_end", v); } })
          )
        )
      ),
      h(
        Group,
        { title: "What it may read", foot: "Whatever you choose, it only reads and tells you: nothing is sent to anyone else, booked, paid or changed." },
        h(
          CardBox,
          null,
          h(
            Row,
            {
              title: "Read connected apps",
              sub: "During check-ins, your bot's connected calendar, Notion, email and Slack are read, strictly read-only, so every task card cites real dates and docs.",
            },
            h(Switch, {
              label: "Read connected apps",
              checked: draft.scout_tools_enabled !== undefined ? !!draft.scout_tools_enabled : true,
              onChange: function (checked) { setField("scout_tools_enabled", !!checked); },
            })
          )
        )
      ),
      h(
        Group,
        { title: "In your own words" },
        h(
          CardBox,
          null,
          h(
            "div",
            { className: "hq-pro-form is-padded" },
            h(
              "div",
              { className: "hq-pro-field" },
              h(Label, null, "Watch for"),
              h("textarea", {
                className: "hq-pro-textarea",
                value: draft.focus_note || "",
                placeholder: "Replies I owe clients, anything with a date this week.",
                onChange: function (e) { setField("focus_note", e.target.value); },
              })
            ),
            h(
              "div",
              { className: "hq-pro-field" },
              h(Label, null, "Leave alone"),
              h("textarea", {
                className: "hq-pro-textarea",
                value: draft.skip_note || "",
                placeholder: "Family plans, passing ideas, routine updates.",
                onChange: function (e) { setField("skip_note", e.target.value); },
              })
            )
          )
        )
      ),
      h(
        Group,
        null,
        h(
          CardBox,
          null,
          h(
            "button",
            {
              type: "button",
              className: "hq-pro-disclose is-row",
              "aria-expanded": showAdvanced,
              onClick: function () { setShowAdvanced(function (v) { return !v; }); },
            },
            h("span", null, showAdvanced ? "Hide Advanced Settings" : "Show Advanced Settings"),
            h(Chevron, { open: showAdvanced })
          )
        )
      ),
      showAdvanced
        ? h(
            React.Fragment,
            null,
            h(
              Group,
              { title: "How it behaves" },
              h(
                CardBox,
                null,
                h(
                  Row,
                  { title: "How much it does", stacked: true },
                  h(
                    Select,
                    { value: draft.autonomy_mode, onValueChange: function (v) { setField("autonomy_mode", v); } },
                    Object.keys(MODE_LABELS).map(function (m) {
                      return h(SelectOption, { key: m, value: m }, MODE_LABELS[m]);
                    })
                  )
                ),
                h(
                  Row,
                  { title: "When it finds something", stacked: true },
                  h(
                    Select,
                    { value: draft.finds_go_to || "chat", onValueChange: function (v) { setField("finds_go_to", v); } },
                    Object.keys(PLACE_LABELS).map(function (place) {
                      return h(SelectOption, { key: place, value: place }, PLACE_LABELS[place]);
                    })
                  )
                ),
                h(
                  Row,
                  { title: "Also sum up these teammate bots (optional)", stacked: true },
                  h(Input, {
                    value: watchBotsText,
                    placeholder: "otto, wren",
                    onChange: function (e) { setField("watch_bots", e.target.value); },
                  })
                )
              )
            ),
            h(
              Group,
              { title: "What it does on its own" },
              h(
                CardBox,
                null,
                ADVANCED_SWITCHES.map(function (row) {
                  return h(
                    Row,
                    { key: row[0], title: row[1], sub: row[2] },
                    h(Switch, {
                      label: row[1],
                      checked: !!draft[row[0]],
                      onChange: function (checked) { setField(row[0], !!checked); },
                    })
                  );
                }),
                h(
                  Row,
                  {
                    title: "Read with command-line tools",
                    sub: "During check-ins, read-only lookups with the local tools you pick below. No general shell is opened.",
                  },
                  h(Switch, {
                    label: "Read with command-line tools",
                    checked: !!draft.cli_read_enabled,
                    onChange: function (checked) { setField("cli_read_enabled", !!checked); },
                  })
                ),
                draft.cli_read_enabled
                  ? Object.keys(CLI_PROGRAM_LABELS).map(function (prog) {
                      return h(
                        Row,
                        { key: prog, title: CLI_PROGRAM_LABELS[prog], indent: true },
                        h(Switch, {
                          label: CLI_PROGRAM_LABELS[prog],
                          checked: (draft.cli_read_programs || []).indexOf(prog) !== -1,
                          onChange: function (checked) { toggleCliProgram(prog, !!checked); },
                        })
                      );
                    })
                  : null
              )
            ),
            h(Group, { title: "Limits" }, h(CardBox, null, ADVANCED_NUMBER_FIELDS.map(numberRow))),
            h(
              Group,
              { title: "Kinds of suggestion to make" },
              h(
                CardBox,
                null,
                Object.keys(CATEGORY_LABELS).map(function (cat) {
                  return h(
                    Row,
                    { key: cat, title: CATEGORY_LABELS[cat] },
                    h(Switch, {
                      label: CATEGORY_LABELS[cat],
                      checked: (draft.disabled_categories || []).indexOf(cat) === -1,
                      onChange: function (checked) { toggleCategory(cat, !!checked); },
                    })
                  );
                })
              )
            )
          )
        : null,
      h("p", { className: "hq-pro-foot is-center" }, "For this bot only · Proactivity (Beta) " + (version || "")),
      dirty
        ? h(
            "div",
            { className: "hq-pro-savebar", role: "group", "aria-label": "Unsaved changes" },
            h("span", { className: "hq-pro-savebar-text" }, "Unsaved changes"),
            h(Button, { size: "sm", ghost: true, disabled: busy, onClick: function () { setDraft(settings); } }, "Discard"),
            h(Button, { size: "sm", disabled: busy, onClick: save }, busy ? "Saving…" : "Save")
          )
        : null
    );
  }

  // ---- The page ----------------------------------------------------------------------------

  function ProactivityBetaPage() {
    const [overview, setOverview] = useState(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState(null);
    const [busy, setBusy] = useState(false);
    const [tab, setTab] = useState("today");
    const [checking, setChecking] = useState(false);
    const { showToast, toast } = useToast ? useToast(3600) : { showToast: function () {}, toast: null };

    const load = useCallback(function () {
      setError(null);
      return SDK.fetchJSON(API + "/overview")
        .then(function (data) {
          setOverview(data);
          setLoading(false);
          // A check started earlier (or from another screen) is still going: keep watching it.
          if (data && data.check && data.check.running) setChecking(true);
        })
        .catch(function (err) {
          setError(err && err.message ? err.message : "Could not load Proactivity (Beta).");
          setLoading(false);
        });
    }, []);

    useEffect(function () {
      load();
    }, [load]);

    // A check runs on the gateway and can take a minute. The page asks how it is going
    // instead of holding one long request open, which a phone gives up on.
    useEffect(
      function () {
        if (!checking) return undefined;
        let stopped = false;
        let timer = null;
        let tries = 0;
        const finish = function (message, tone) {
          if (stopped) return;
          setChecking(false);
          if (message) showToast(message, tone || "success");
          load();
        };
        const ask = function () {
          tries += 1;
          SDK.fetchJSON(API + "/sweep")
            .then(function (res) {
              if (stopped) return;
              const check = (res && res.check) || {};
              if (check.running && tries < 160) {
                timer = setTimeout(ask, 1500);
              } else if (check.running) {
                finish("The check is still running. Look again in a minute.", "success");
              } else if (check.error) {
                finish(check.error, "error");
              } else {
                finish(checkLine(check.result), "success");
              }
            })
            .catch(function () {
              if (stopped) return;
              if (tries < 160) timer = setTimeout(ask, 3000);
              else finish("Could not reach the gateway to ask how the check went.", "error");
            });
        };
        timer = setTimeout(ask, 900);
        return function () {
          stopped = true;
          if (timer) clearTimeout(timer);
        };
      },
      [checking, load, showToast]
    );

    const call = useCallback(
      function (path, method, payload, done, failed) {
        setBusy(true);
        const options = { method: method };
        if (payload !== undefined) {
          options.headers = { "content-type": "application/json" };
          options.body = JSON.stringify(payload);
        }
        return SDK.fetchJSON(API + path, options)
          .then(function (res) {
            const message = typeof done === "function" ? done(res) : done;
            if (message) showToast(message, "success");
            return load().then(function () { return true; });
          })
          .catch(function (err) {
            showToast((err && err.message) || failed, "error");
            return false;
          })
          .finally(function () {
            setBusy(false);
          });
      },
      [load, showToast]
    );

    const patchSettings = useCallback(
      function (patch, message) {
        return call("/settings", "PATCH", patch, message, "Could not save.");
      },
      [call]
    );

    const onRespond = useCallback(
      function (offerId, action, snoozeHours) {
        const said = { accept: "Marked done.", edited_accept: "Copied and marked done.", snooze: "Snoozed for a day.", dismiss: "Dismissed." };
        return call(
          "/offers/" + encodeURIComponent(offerId) + "/respond",
          "POST",
          { action: action, snooze_hours: snoozeHours || 24 },
          said[action] || "Saved.",
          "That did not go through."
        );
      },
      [call]
    );

    const onCopied = useCallback(
      function (copied) {
        if (!copied) showToast("Could not copy it. Select the draft and copy it by hand; nothing was marked done.", "error");
      },
      [showToast]
    );

    const onCheck = useCallback(
      function () {
        setBusy(true);
        return SDK.fetchJSON(API + "/sweep", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({}),
        })
          .then(function () {
            setChecking(true);
          })
          .catch(function (err) {
            showToast((err && err.message) || "The check could not start.", "error");
          })
          .finally(function () {
            setBusy(false);
          });
      },
      [showToast]
    );

    const onScout = useCallback(
      function () {
        return call("/checkin", "POST", {}, "Check-in started. Look in this bot's chat.", "Could not start the check-in.");
      },
      [call]
    );

    const onCardAction = useCallback(
      function (cardId, action) {
        const path = "/tasks/" + encodeURIComponent(cardId) + "/" + (action === "start" ? "start" : "hide");
        const msg = action === "start" ? "Marked started." : "Hidden; the bot will skip this topic.";
        return call(path, "POST", {}, msg, "Could not update the task card.");
      },
      [call]
    );

    const onAllowTopic = useCallback(
      function (topicKey) {
        return call(
          "/taste/" + encodeURIComponent(topicKey),
          "DELETE",
          undefined,
          "Topic allowed again.",
          "Could not update the topic."
        );
      },
      [call]
    );

    const onPreviewPacket = useCallback(
      function () {
        return SDK.fetchJSON(API + "/packet/preview")
          .catch(function (err) {
            showToast((err && err.message) || "Could not load it.", "error");
            return null;
          });
      },
      [showToast]
    );

    const onAddLoop = useCallback(
      function (payload) {
        return call("/loops", "POST", payload, function (res) {
          return res && res.created ? "Added." : "That one is already listed.";
        }, "Could not add it.");
      },
      [call]
    );

    const onPatchLoop = useCallback(
      function (loopId, payload, message) {
        return call("/loops/" + encodeURIComponent(loopId), "PATCH", payload, message || "Saved.", "Could not save it.");
      },
      [call]
    );

    const onAddWatch = useCallback(
      function (payload) {
        return call("/watches", "POST", payload, "Now watching it.", "Could not add it.");
      },
      [call]
    );

    const onDeleteWatch = useCallback(
      function (watchId) {
        return call("/watches/" + encodeURIComponent(watchId), "DELETE", undefined, "Removed.", "Could not remove it.");
      },
      [call]
    );

    const onResetCalibration = useCallback(
      function (category) {
        return call("/calibration/reset", "POST", { category: category }, "Started over: every kind is suggested as usual.", "Could not reset.");
      },
      [call]
    );

    if (loading) {
      return h(
        "div",
        { className: "hq-pro-page", "aria-busy": "true" },
        h("div", { className: "hq-pro-card hq-pro-ghost is-short" }),
        h("div", { className: "hq-pro-card hq-pro-ghost" }),
        h("p", { className: "hq-pro-foot is-center" }, "Loading…")
      );
    }
    if (error || !overview) {
      return h(
        "div",
        { className: "hq-pro-page" },
        h(
          Group,
          { title: "Could not load Proactivity (Beta)" },
          h(
            CardBox,
            null,
            h(
              "div",
              { className: "hq-pro-item" },
              h("p", { className: "hq-pro-text" }, error || "Unknown error"),
              h("div", { className: "hq-pro-actions" }, h(Button, { size: "sm", onClick: load }, "Try Again"))
            )
          )
        )
      );
    }

    const st = overview.status;
    const enabled = !!st.enabled;
    const turn = function (on) {
      patchSettings({ enabled: on }, on ? "Proactivity (Beta) is on." : "Proactivity (Beta) is off.");
    };

    return h(
      "div",
      { className: "hq-pro-page" },
      Toast ? h(Toast, { toast: toast }) : null,
      h(
        "div",
        { className: "hq-pro-card hq-pro-head" },
        h(
          "div",
          { className: "hq-pro-row-copy" },
          h(
            "h1",
            { className: "hq-pro-head-title" },
            "Proactivity",
            h("span", { className: "hq-pro-beta" }, "Beta")
          ),
          h("div", { className: "hq-pro-row-sub" }, headLine(st))
        ),
        h(Switch, { label: "Proactivity", checked: enabled, disabled: busy, onChange: turn })
      ),
      !enabled
        ? h(OffExplainer, { saving: busy, onEnable: function () { turn(true); } })
        : h(
            React.Fragment,
            null,
            h(Segmented, {
              label: "Proactivity",
              value: tab,
              onChange: setTab,
              options: [
                ["today", "Today"],
                ["loops", "Open Items"],
                ["history", "History"],
                ["settings", "Settings"],
              ],
            }),
            tab === "loops"
              ? h(OpenItemsTab, {
                  overview: overview,
                  busy: busy,
                  onAddLoop: onAddLoop,
                  onPatchLoop: onPatchLoop,
                  onAddWatch: onAddWatch,
                  onDeleteWatch: onDeleteWatch,
                })
              : tab === "history"
                ? h(HistoryTab, {
                    overview: overview,
                    busy: busy,
                    onResetCalibration: onResetCalibration,
                    onAllowTopic: onAllowTopic,
                  })
                : tab === "settings"
                  ? h(SettingsTab, {
                      settings: st.settings,
                      timezone: st.timezone,
                      version: st.version,
                      busy: busy,
                      onSave: function (next) { patchSettings(next, "Saved."); },
                      onInvalid: function (message) { showToast(message, "error"); },
                    })
                  : h(TodayTab, {
                      overview: overview,
                      busy: busy,
                      checking: checking,
                      onRespond: onRespond,
                      onCheck: onCheck,
                      onScout: onScout,
                      onCopied: onCopied,
                      onCardAction: onCardAction,
                      onPreviewPacket: onPreviewPacket,
                    })
          )
    );
  }

  window.__HERMES_PLUGINS__.register(PLUGIN_NAME, ProactivityBetaPage);
})();
