import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const pluginRoot = path.resolve(__dirname, "..");
const bundlePath = path.join(pluginRoot, "dashboard", "dist", "index.js");
const version = JSON.parse(fs.readFileSync(path.join(pluginRoot, "dashboard", "manifest.json"), "utf8")).version;

// Words the 0.2.0 page used that only its author understood. None may come back.
const JARGON = [/Tier \d/, /ctx\.llm/, /\bconf\b/, /Bar \d+%/, /Deterministic/, /Signal-Gated/i, /sweep/i, /calibration/i,
  /open[- ]loop/i, /\bLLM\b/, /watermark/i];

/** A tiny stand-in for React and the Hermes plugin SDK: enough to render the page to a tree. */
function harness({ clipboard } = {}) {
  const registered = new Map();
  const calls = [];
  const toasts = [];
  let overview = null;
  let stateIdx = 0;
  let states = [];

  const React = {
    Fragment: Symbol("Fragment"),
    createElement(type, props, ...children) {
      const flat = children.length <= 1 ? children[0] : children;
      return { type, props: Object.assign({}, props, { children: flat }) };
    },
  };
  const hooks = {
    useState(init) {
      const i = stateIdx++;
      if (!(i in states)) states[i] = typeof init === "function" ? init() : init;
      return [states[i], (next) => { states[i] = typeof next === "function" ? next(states[i]) : next; }];
    },
    useEffect() {},
    useCallback(fn) { return fn; },
    useMemo(fn) { return fn(); },
    useToast() { return { toast: null, showToast(message, tone) { toasts.push({ message, tone }); } }; },
  };
  const pass = (tag) => (props) => React.createElement(tag, props, props && props.children);
  const components = {
    Card: pass("div"), CardHeader: pass("div"), CardTitle: pass("h3"), CardDescription: pass("p"),
    CardContent: pass("div"), Badge: pass("span"), Button: pass("button"), Checkbox: pass("input"),
    Input: pass("input"), Label: pass("label"), Select: pass("select"), SelectOption: pass("option"),
    Toast: () => null,
  };
  const sandbox = {
    window: {
      __HERMES_PLUGINS__: { register(name, Component) { registered.set(name, Component); } },
      __HERMES_PLUGIN_SDK__: {
        React,
        hooks,
        components,
        utils: { cn: (...a) => a.filter(Boolean).join(" "), isoTimeAgo: () => "just now" },
        fetchJSON: async (url, options) => {
          calls.push({ url, method: (options && options.method) || "GET", body: options && options.body ? JSON.parse(options.body) : null });
          return overview;
        },
      },
    },
    navigator: clipboard ? { clipboard } : {},
    Date, Object, Array, Number, String, Math, Set, JSON, Promise, encodeURIComponent,
    setTimeout, clearTimeout,
  };
  vm.runInNewContext(fs.readFileSync(bundlePath, "utf8"), sandbox, { filename: bundlePath });
  const Page = registered.get("hermes-hq-proactive");

  /** Render with the page's own state seeded: overview, loading, error, busy, tab, checking. */
  function render(data, tab = "today", more = []) {
    overview = data;
    stateIdx = 0;
    states = [data, false, null, false, tab, false, ...more];
    return expand(Page({}));
  }
  function expand(node) {
    if (node == null || typeof node !== "object") return node;
    if (Array.isArray(node)) return node.map(expand);
    if (typeof node.type === "function") return expand(node.type(node.props || {}));
    return { type: node.type, props: Object.assign({}, node.props, { children: expand(node.props && node.props.children) }) };
  }
  return { registered, render, calls, toasts };
}

function text(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(text).join(" ");
  return text(node.props && node.props.children);
}

function all(node, pred, out = []) {
  if (node == null || typeof node !== "object") return out;
  if (Array.isArray(node)) { node.forEach((n) => all(n, pred, out)); return out; }
  if (pred(node)) out.push(node);
  all(node.props && node.props.children, pred, out);
  return out;
}

const button = (tree, label) => all(tree, (n) => n.type === "button" && text(n).trim() === label)[0];
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

function overviewOff() {
  return {
    status: {
      plugin: "hermes-hq-proactive", version, beta: true, enabled: false, autonomy_mode: "prep",
      quiet_hours_active: false, timezone: "America/Chicago", local_time: "14:00",
      budgets: { offers_used_24h: 0, offers_limit_24h: 6, interrupts_used_24h: 0, interrupts_limit_24h: 2,
        messages_used_24h: 1, messages_limit_24h: 3 },
      counts: { pending_offers: 0, open_loops: 0, snoozed_loops: 0, active_watches: 0 },
      last_check: null, brief_job: "off",
      inbox: { goes_to: "chat", state: "chat", to_chat: true, to_ideas: false,
        note: "The bot looks into what it finds and messages you in its chat." },
      settings: {
        enabled: false, autonomy_mode: "prep", quiet_start: "22:00", quiet_end: "08:00", brief_hour: 8,
        daily_offer_budget: 6, daily_interrupt_budget: 2, stale_waiting_days: 3, scan_lookback_hours: 72,
        max_context_loops: 3, daily_brief_enabled: true, finds_go_to: "chat", chat_lookup: true,
        daily_message_budget: 3, disabled_categories: [],
      },
    },
    check: { running: false, result: null, error: null },
    brief: null, pending_offers: [], loops: [], watches: [], calibration: [], audit: [],
  };
}

function overviewOn() {
  const data = overviewOff();
  data.status.enabled = true;
  data.status.settings.enabled = true;
  data.status.settings.morning_checkin = true;
  data.status.settings.checkin_time = "08:00";
  data.status.settings.checkin_days = "daily";
  data.status.settings.midday_checkin = false;
  data.status.settings.midday_time = "13:00";
  data.status.settings.scout_tools_enabled = true;
  data.status.settings.cli_read_enabled = false;
  data.status.settings.cli_read_programs = ["gh", "gws", "spark"];
  data.status.settings.watch_bots = [];
  data.status.brief_job = "on";
  data.status.counts = { pending_offers: 2, open_loops: 2, snoozed_loops: 0, active_watches: 1 };
  data.status.last_check = { at: "2026-03-04T19:00:00Z", summary: "Checked: read 4 new messages in 1 chat, made 1 suggestion (sent to Tasks › Ideas)." };
  data.brief = {
    brief_date: "2026-03-04", summary: "2 suggestions waiting and 1 open item. First: Send the signed lease back.",
    highlights: [{ kind: "offer", id: "of_1", title: "Send the signed lease back", note: "Due in about 5 h.", tier: 1, where: "ideas" }],
  };
  data.checkins = [
    { id: "ck_1", slot: "morning", local_date: "2026-03-04", trigger: "cron", started_at: "2026-03-04T14:00:00Z",
      finished_at: "2026-03-04T14:00:22Z", outcome: "said", tool_calls: 3, blocked_calls: 0, card_ids: ["pt-1111111111"] },
  ];
  data.deck_tasks = [
    { card_id: "pt-1111111111", title: "Draft Tuesday standup notes", pitch: "Three open items overlap Tuesday's agenda.",
      source: "Calendar · Tue 09:00", status: "pending", created_at: "2026-03-04T14:00:15Z" },
  ];
  data.taste = [];
  data.pending_offers = [
    { id: "of_1", category: "prepared_draft", tier: 1, title: "Send the signed lease back", summary: "Due in about 5 h.",
      draft_content: "", delivered_to: "ideas", idea_id: "idea1", confidence: 0.82, created_at: "2026-03-04T12:00:00Z" },
    { id: "of_2", category: "follow_up", tier: 2, title: "Gone quiet with Acme: the shelving quote", summary: "Nothing has moved on this for 4 day(s).",
      draft_content: "Hello, checking in on the shelving quote.", delivered_to: "page", confidence: 0.78, created_at: "2026-03-04T12:00:00Z" },
    { id: "of_3", category: "next_step", tier: 1, title: "Check the train times for Saturday", summary: "You said you would look them up.",
      draft_content: "", delivered_to: "chat", said_at: "2026-03-04T18:00:00Z", confidence: 0.8, created_at: "2026-03-04T17:00:00Z" },
    { id: "of_4", category: "next_step", tier: 1, title: "Compare the two venue quotes", summary: "Both quotes are in.",
      draft_content: "", delivered_to: "chat", said_at: null, confidence: 0.8, created_at: "2026-03-04T19:30:00Z" },
  ];
  data.loops = [
    { id: "lp_1", kind: "waiting_on", owner: "external", title: "Waiting on the shelving quote", status: "open", counterparty: "Acme",
      due_at: null, detail: "", updated_at: "2026-03-01T12:00:00Z" },
    { id: "lp_2", kind: "follow_up", owner: "bot", title: "Check back on the venue options", status: "open", counterparty: "",
      due_at: "2026-03-06T23:00:00Z", detail: "", updated_at: "2026-03-03T12:00:00Z" },
    { id: "lp_3", kind: "commitment", owner: "user", title: "Renew the parking permit", status: "resolved", counterparty: "",
      due_at: null, detail: "", resolved_by: "scan", updated_at: "2026-03-03T12:00:00Z" },
    { id: "lp_4", kind: "commitment", owner: "user", title: "Order new shelf brackets", status: "dropped", counterparty: "",
      due_at: null, detail: "", resolved_by: "idea_dismissed", updated_at: "2026-03-03T12:00:00Z" },
  ];
  data.watches = [{ id: "wt_1", kind: "deadline", label: "Release freeze", target: "2026-03-10" }];
  data.calibration = [
    { category: "follow_up", threshold: 0.7, accepted: 1, edited: 0, snoozed: 0, dismissed: 3, ignored: 4, auto_paused_until: null },
    { category: "next_step", threshold: 0.55, accepted: 0, edited: 0, snoozed: 0, dismissed: 0, ignored: 0, auto_paused_until: null },
  ];
  data.audit = [{ id: 1, event_type: "sweep_completed", summary: "Checked: made 1 suggestion.", tokens_used: 140, at: "2026-03-04T19:00:00Z", outcome: "completed" }];
  return data;
}

// The layout the 0.6.0-beta.1 page had and the owner turned down: a paragraph and four number tiles over every tab,
// boxes inside boxes, tick circles for settings. None of its class names may come back.
const OLD_LOOK = ["hq-pro-hero", "hq-pro-stats", "hq-pro-stat", "hq-pro-tabs", "hq-pro-tier-box", "hq-pro-grid-2"];
const classes = (tree) => all(tree, (n) => n.props && typeof n.props.className === "string").flatMap((n) => n.props.className.split(/\s+/));
const items = (tree) => all(tree, (n) => n.props && /(^| )hq-pro-item( |$)/.test(n.props.className || ""));
const labelled = (tree, label) => all(tree, (n) => n.props && n.props["aria-label"] === label)[0];

test("off: says so plainly and offers to turn it on", () => {
  const ui = harness();
  assert.equal(ui.registered.has("hermes-hq-proactive"), true);
  const tree = ui.render(overviewOff());
  const page = text(tree);
  assert.match(page, /Beta/);
  assert.match(page, /Off\. Nothing is read, noted or sent\./);
  assert.match(page, /Turn On Proactivity \(Beta\)/);
  assert.match(page, /Only reads and suggests/);
  // Off shows no tabs at all.
  assert.equal(all(tree, (n) => n.props && n.props.role === "tab").length, 0);
  for (const word of JARGON) assert.doesNotMatch(page, word);
});

test("the switch at the top turns it on and off", async () => {
  const ui = harness();
  const sw = labelled(ui.render(overviewOff()), "Proactivity");
  assert.equal(sw.props.role, "switch");
  assert.equal(sw.props["aria-checked"], false);
  sw.props.onClick();
  await settle();
  const saved = ui.calls.filter((c) => c.method === "PATCH");
  assert.equal(saved.length, 1);
  assert.deepEqual(saved[0].body, { enabled: true });
});

test("the top is one short row and four tabs that fit, on every tab", () => {
  const ui = harness();
  for (const tab of ["today", "loops", "history", "settings"]) {
    const tree = ui.render(overviewOn(), tab);
    const used = classes(tree);
    for (const old of OLD_LOOK) assert.equal(used.includes(old), false, `${tab}: ${old}`);
    const tabs = all(tree, (n) => n.props && n.props.role === "tablist")[0];
    assert.deepEqual(all(tabs, (n) => n.props && n.props.role === "tab").map((n) => text(n).trim()),
      ["Today", "Open Items", "History", "Settings"]);
    // No tick circles: a setting that is on or off is a switch.
    assert.equal(all(tree, (n) => n.props && n.props.role === "checkbox").length, 0, tab);
  }
  // One line under the name says what happens next (14:00 on the Hermes clock, check-in at 08:00).
  assert.match(text(ui.render(overviewOn())), /Proactivity\s*Beta\s*Next check-in tomorrow, /);
});

test("on: every tab renders in plain words", () => {
  const ui = harness();
  const pages = {};
  for (const tab of ["today", "loops", "history", "settings"]) {
    pages[tab] = text(ui.render(overviewOn(), tab));
    for (const word of JARGON) assert.doesNotMatch(pages[tab], word, `${tab}: ${word}`);
  }
  const settingsAdv = text(ui.render(overviewOn(), "settings", [overviewOn().status.settings, true]));
  for (const word of JARGON) assert.doesNotMatch(settingsAdv, word, `settings-advanced: ${word}`);

  // Today: when it speaks next, the limits, what it found and where finds go.
  assert.match(pages.today, /Next check-in\s*Morning check-in, posted in this bot's chat\.\s*Tomorrow, /);
  assert.match(pages.today, /Messages in 24 hours\s*Your limit is 3 a day\.\s*1 of 3/);
  assert.match(pages.today, /Quiet hours/);
  assert.match(pages.today, /The bot looks into what it finds and messages you in its chat/);
  assert.match(pages.today, /What it found\s*4/);
  assert.match(pages.today, /Said in the bot's chat/);
  assert.match(pages.today, /Next message/);
  assert.match(pages.today, /What the next check-in will see/);
  assert.match(pages.today, /Task cards\s*1/);
  assert.match(pages.today, /Calendar · Tue 09:00/);
  assert.match(pages.today, /Last check just now\. Read 4 new messages/);
  assert.match(pages.today, /In Tasks › Ideas/);
  assert.match(pages.today, /Time-sensitive/);
  assert.match(pages.today, /Marking it done only records your answer/);
  assert.match(pages.today, /Find New Items/);
  assert.match(pages.today, /Recent check-ins\s*Morning check-in/);
  assert.doesNotMatch(pages.today, /2026-03-04/);
  // A find is listed once: the old page showed each one twice, in the brief and again below.
  assert.equal(pages.today.split("Send the signed lease back").length - 1, 1);
  // Open items: the list comes first; three filters with counts; who said it.
  assert.match(pages.loops, /Open\s*2/);
  assert.match(pages.loops, /Snoozed\s*0/);
  assert.match(pages.loops, /Closed\s*2/);
  assert.match(pages.loops, /The bot said it would/);
  assert.match(pages.loops, /Things to watch\s*1/);
  assert.doesNotMatch(pages.loops, /Said I would\s*The bot said it would/);
  // History: what it learned in words, and what a check cost.
  assert.match(pages.history, /Suggested less often, because you turned some down/);
  assert.match(pages.history, /Never looked at: 4/);
  assert.match(pages.history, /Nothing yet for: /);
  assert.match(pages.history, /used 140 tokens/);
  // Settings (Basic + Advanced): clock, check-in schedule, connected apps, and advanced options.
  assert.match(pages.settings, /America\/Chicago/);
  assert.match(pages.settings, /Most messages a day/);
  assert.match(pages.settings, /Morning check-in/);
  assert.match(pages.settings, /Midday check-in/);
  assert.match(pages.settings, /Read connected apps/);
  assert.match(pages.settings, /Show Advanced Settings/);
  assert.match(pages.settings, new RegExp("Proactivity \\(Beta\\) " + version.replace(/\./g, "\\.")));
  assert.match(settingsAdv, /When it finds something\s*The bot messages me in its chat\s*Make it a card in Tasks › Ideas\s*Keep it on this page/);
  assert.match(settingsAdv, /Look into it before messaging me/);
  assert.match(settingsAdv, /Read with command-line tools/);
});

test("Open Items shows the list before any form; Add opens the form", () => {
  const ui = harness();
  const closedForm = ui.render(overviewOn(), "loops");
  assert.equal(all(closedForm, (n) => n.type === "form").length, 0);
  assert.equal(all(closedForm, (n) => n.type === "button" && text(n).trim() === "Add").length, 2);
  // The tab's own states: filter, then whether the add form is open.
  const openForm = ui.render(overviewOn(), "loops", ["open", true]);
  assert.equal(all(openForm, (n) => n.type === "form").length, 1);
  assert.ok(button(openForm, "Add Item"));
  assert.match(text(openForm), /What is open/);
});

test("an open item fits its four actions on one row of short words", async () => {
  const ui = harness();
  const tree = ui.render(overviewOn(), "loops");
  const first = items(tree).find((c) => /shelving quote/.test(text(c)));
  assert.deepEqual(all(first, (n) => n.type === "button").map((b) => text(b).trim()), ["Mark Done", "Snooze", "Edit", "Drop"]);
  button(first, "Snooze").props.onClick();
  await settle();
  const patched = ui.calls.filter((c) => c.method === "PATCH");
  assert.equal(patched.length, 1);
  assert.deepEqual(patched[0].body, { snooze_hours: 48 });
  assert.match(ui.toasts.at(-1).message, /Snoozed for 2 days/);
});

test("History shows topic taste rows with one-tap Allow Again", async () => {
  const ui = harness();
  const data = overviewOn();
  data.taste = [
    { topic_key: "vendor|quote", label: "Vendor quote follow-up", started: 0, hidden: 2, ignored: 0,
      consecutive_hides: 2, suppressed_until: "2099-01-01T00:00:00Z" },
    { topic_key: "standup|notes", label: "Tuesday standup notes", started: 3, hidden: 0, ignored: 0,
      consecutive_hides: 0, suppressed_until: null },
  ];
  const tree = ui.render(data, "history");
  const page = text(tree);
  for (const word of JARGON) assert.doesNotMatch(page, word, `taste: ${word}`);
  assert.match(page, /Vendor quote follow-up/);
  assert.match(page, /Tuesday standup notes/);
  assert.match(page, /Helpful/);
  assert.match(page, /Allow Again/);
  button(tree, "Allow Again").props.onClick();
  await settle();
  const deleted = ui.calls.filter((c) => c.method === "DELETE");
  assert.equal(deleted.length, 1);
  assert.match(deleted[0].url, /\/taste\/vendor%7Cquote$/);
});

test("Start Over asks first, and only then forgets", async () => {
  const ui = harness();
  const asked = ui.render(overviewOn(), "history");
  assert.doesNotMatch(text(asked), /Forget what it has learned\?/);
  assert.ok(button(asked, "Start Over"));
  assert.equal(ui.calls.filter((c) => c.method === "POST").length, 0);
  // The tab's own first state is whether it is asking.
  const confirming = ui.render(overviewOn(), "history", [true]);
  assert.match(text(confirming), /Forget what it has learned\?/);
  assert.ok(button(confirming, "Cancel"));
  button(confirming, "Start Over").props.onClick();
  await settle();
  const posted = ui.calls.filter((c) => c.method === "POST");
  assert.equal(posted.length, 1);
  assert.match(posted[0].url, /\/calibration\/reset$/);
});

test("a long activity list shows the newest dozen until asked for all", () => {
  const ui = harness();
  const data = overviewOn();
  data.audit = Array.from({ length: 30 }, (_, i) => ({
    id: i + 1, event_type: "sweep_quiet", summary: `Checked: nothing new (${i + 1}).`, tokens_used: 0,
    at: "2026-03-04T19:00:00Z", outcome: "completed",
  }));
  const some = text(ui.render(data, "history"));
  assert.match(some, /nothing new \(12\)/);
  assert.doesNotMatch(some, /nothing new \(13\)/);
  assert.match(some, /Show All 30/);
  const everything = text(ui.render(data, "history", [false, true]));
  assert.match(everything, /nothing new \(30\)/);
  assert.match(everything, /Show Fewer/);
});

test("Check In Now posts to /checkin and the preview row fetches /packet/preview", async () => {
  const ui = harness();
  const tree = ui.render(overviewOn(), "today");
  button(tree, "Check In Now").props.onClick();
  await settle();
  assert.ok(ui.calls.some((c) => c.method === "POST" && c.url.endsWith("/checkin")));

  button(tree, "What the next check-in will see").props.onClick();
  await settle();
  assert.ok(ui.calls.some((c) => c.method === "GET" && c.url.endsWith("/packet/preview")));
});

test("a suggestion in Tasks › Ideas can only be dismissed here; one on the page can be answered", () => {
  const ui = harness();
  const cards = items(ui.render(overviewOn()));
  const inIdeas = cards.find((c) => /Send the signed lease back/.test(text(c)));
  const onPage = cards.find((c) => /shelving quote/.test(text(c)));
  assert.deepEqual(all(inIdeas, (n) => n.type === "button").map((b) => text(b).trim()), ["Dismiss"]);
  assert.deepEqual(all(onPage, (n) => n.type === "button").map((b) => text(b).trim()),
    ["Mark Done", "Copy Draft & Mark Done", "Snooze a Day", "Dismiss"]);
});

test("something the bot said in its chat can be rated here; one still to be said can only be dismissed", () => {
  const ui = harness();
  const cards = items(ui.render(overviewOn()));
  const said = cards.find((c) => /train times/.test(text(c)));
  const next = cards.find((c) => /venue quotes/.test(text(c)));
  assert.match(text(said), /The bot messaged you about this/);
  assert.deepEqual(all(said, (n) => n.type === "button").map((b) => text(b).trim()), ["It Helped", "Not Helpful"]);
  assert.match(text(next), /will look into this and message you at the next check/);
  assert.deepEqual(all(next, (n) => n.type === "button").map((b) => text(b).trim()), ["Dismiss"]);

  // Where finds go elsewhere, the page says so and counts finds, not messages.
  const data = overviewOn();
  data.status.inbox = { goes_to: "ideas", state: "ok", to_chat: false, to_ideas: true, note: "What it finds goes to Tasks › Ideas in the app." };
  const page = text(harness().render(data));
  assert.match(page, /What it finds goes to Tasks › Ideas in the app/);
  assert.match(page, /Found in 24 hours\s*Your limit is 6 a day\.\s*0 of 6/);
});

test("a closed item says who closed it and can be reopened", () => {
  const ui = harness();
  // The Open Items tab's own first state is its filter. Done and Dropped are one list, each row saying which.
  const closed = ui.render(overviewOn(), "loops", ["closed"]);
  assert.match(text(closed), /Done[\s\S]*Closed by a check, which saw in your chats that it was done/);
  assert.match(text(closed), /Dropped[\s\S]*Closed by you, by dismissing it in Tasks › Ideas/);
  assert.equal(all(closed, (n) => n.type === "button" && text(n).trim() === "Reopen").length, 2);
});

test("an item past its date is marked overdue", () => {
  const ui = harness();
  const data = overviewOn();
  data.loops[0].due_at = "2020-01-01T12:00:00Z";
  assert.match(text(ui.render(data, "loops")), /Overdue · /);
  const ahead = overviewOn();
  ahead.loops[1].due_at = "2099-03-06T23:00:00Z";
  const later = text(ui.render(ahead, "loops"));
  assert.doesNotMatch(later, /Overdue/);
  assert.match(later, /Due /);
});

test("copying a draft marks it done only when the copy worked", async () => {
  const failing = harness({ clipboard: { writeText: () => Promise.reject(new Error("denied")) } });
  button(failing.render(overviewOn()), "Copy Draft & Mark Done").props.onClick();
  await settle();
  assert.equal(failing.calls.filter((c) => c.method === "POST").length, 0);
  assert.match(failing.toasts.at(-1).message, /Could not copy it/);

  const working = harness({ clipboard: { writeText: () => Promise.resolve() } });
  button(working.render(overviewOn()), "Copy Draft & Mark Done").props.onClick();
  await settle();
  const posted = working.calls.filter((c) => c.method === "POST");
  assert.equal(posted.length, 1);
  assert.match(posted[0].url, /offers\/of_2\/respond$/);
  assert.equal(posted[0].body.action, "edited_accept");
});

test("Save shows only when something changed, and stays in view until saved or discarded", () => {
  const ui = harness();
  const data = overviewOn();
  const untouched = ui.render(data, "settings");
  assert.equal(button(untouched, "Save"), undefined);
  assert.doesNotMatch(text(untouched), /Unsaved changes/);
  // The same list in another order is not a change.
  const reordered = Object.assign({}, data.status.settings, { cli_read_programs: ["spark", "gh", "gws"] });
  assert.equal(button(ui.render(data, "settings", [reordered]), "Save"), undefined);

  const changed = ui.render(data, "settings", [Object.assign({}, data.status.settings, { midday_checkin: true })]);
  assert.match(text(changed), /Unsaved changes/);
  assert.ok(button(changed, "Save"));
  assert.ok(button(changed, "Discard"));
  assert.ok(classes(changed).includes("hq-pro-savebar"));
});

test("times are picked, not typed, and a switch that is off hides its own rows", () => {
  const ui = harness();
  const data = overviewOn();
  const tree = ui.render(data, "settings");
  const morning = labelled(tree, "Morning check-in time");
  assert.equal(morning.type, "input");
  assert.equal(morning.props.type, "time");
  assert.equal(morning.props.value, "08:00");
  assert.equal(labelled(tree, "Quiet hours start").props.type, "time");
  // Midday is off: its time row is not shown until it is on.
  assert.equal(labelled(tree, "Midday check-in time"), undefined);
  const middayOn = ui.render(data, "settings", [Object.assign({}, data.status.settings, { midday_checkin: true })]);
  assert.equal(labelled(middayOn, "Midday check-in time").props.value, "13:00");
  assert.equal(labelled(middayOn, "Midday check-in").props["aria-checked"], true);
});

test("an emptied number is refused instead of being saved as 0", async () => {
  const ui = harness();
  const data = overviewOn();
  const emptied = Object.assign({}, data.status.settings, { daily_offer_budget: "" });
  // The Settings tab's own first state is its draft.
  button(ui.render(data, "settings", [emptied]), "Save").props.onClick();
  await settle();
  assert.equal(ui.calls.filter((c) => c.method === "PATCH").length, 0);
  assert.match(ui.toasts.at(-1).message, /Give a number for “Most finds a day”/);

  const typed = Object.assign({}, data.status.settings, { daily_offer_budget: "4", brief_hour: "99" });
  button(ui.render(data, "settings", [typed]), "Save").props.onClick();
  await settle();
  const saved = ui.calls.filter((c) => c.method === "PATCH");
  assert.equal(saved.length, 1);
  assert.equal(saved[0].body.daily_offer_budget, 4);
  assert.equal(saved[0].body.brief_hour, 23);
});

test("Find New Items starts the check and does not wait for it", async () => {
  const ui = harness();
  button(ui.render(overviewOn()), "Find New Items").props.onClick();
  await settle();
  const posted = ui.calls.filter((c) => c.method === "POST");
  assert.equal(posted.length, 1);
  assert.match(posted[0].url, /\/sweep$/);
});

test("Daytime radar renders cleanly and saves numeric interval", async () => {
  const ui = harness();
  const data = overviewOn();
  data.status.settings.live_radar_hours = 3;
  data.checkins = [
    { id: "ck_rad1", slot: "radar", outcome: "quiet", started_at: "2026-06-10T16:00:00Z", tool_calls: 3, blocked_calls: 0, card_ids: [] },
  ];
  const todayTree = ui.render(data, "today");
  assert.match(text(todayTree), /Daytime radar\s*Looks quietly and only messages you if something urgent comes up\.\s*Every 3 hours/);
  assert.match(text(todayTree), /Recent check-ins\s*Daytime radar/);
  assert.match(text(todayTree), /Nothing to say/);
  for (const bad of JARGON) assert.doesNotMatch(text(todayTree), bad);

  const settingsDraft = Object.assign({}, data.status.settings, { live_radar_hours: "2" });
  const settingsTree = ui.render(data, "settings", [settingsDraft]);
  assert.match(text(settingsTree), /Daytime radar\s*Looks quietly through the day\. Silent unless something is urgent\./);
  for (const bad of JARGON) assert.doesNotMatch(text(settingsTree), bad);
  button(settingsTree, "Save").props.onClick();
  await settle();
  const saved = ui.calls.filter((c) => c.method === "PATCH");
  assert.equal(saved.length, 1);
  assert.equal(saved[0].body.live_radar_hours, 2);
});

test("the next check-in follows the Hermes clock, the days and the midday setting", () => {
  const ui = harness();
  const at = (patch, status = {}) => {
    const data = overviewOn();
    Object.assign(data.status.settings, patch);
    Object.assign(data.status, status);
    return text(ui.render(data));
  };
  // Before the morning time: today. After it: tomorrow, or midday today when that is on.
  assert.match(at({}, { local_time: "06:30" }), /Next check-in today, /);
  assert.match(at({}, { local_time: "14:00" }), /Next check-in tomorrow, /);
  assert.match(at({ morning_checkin: false, daily_brief_enabled: false }), /On\. No check-in is scheduled\./);
  assert.match(at({}, { brief_job: "unavailable" }), /could not be scheduled on this Hermes/);
  assert.match(at({}, { quiet_hours_active: true }), /Quiet hours now\. Next check-in /);
});
