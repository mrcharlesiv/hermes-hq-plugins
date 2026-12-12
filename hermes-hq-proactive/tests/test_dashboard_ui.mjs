// The Proactivity page, drawn and pressed without a browser.
//
// The page is one script for Hermes Desktop and Hermes HQ, so these tests give it a small React
// (state, effects and refs that really work), a clock and timers they control, and a pretend
// Hermes that answers its requests. Every name and line in here is made up.

process.env.TZ = "America/Chicago";

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const pluginRoot = path.resolve(__dirname, "..");
const bundlePath = path.join(pluginRoot, "dashboard", "dist", "index.js");
const stylePath = path.join(pluginRoot, "dashboard", "dist", "style.css");
const manifest = JSON.parse(fs.readFileSync(path.join(pluginRoot, "dashboard", "manifest.json"), "utf8"));
const version = manifest.version;
const API = "/api/plugins/hermes-hq-proactive";

// 14:00 on a Wednesday on the Hermes clock (America/Chicago).
const NOW = Date.parse("2026-03-04T20:00:00Z");

// Words only the plugin's author understood. None may reach the page.
const JARGON = [/Tier \d/, /ctx\.llm/, /\bconf\b/, /Bar \d+%/, /Deterministic/, /Signal-Gated/i, /sweep/i, /calibration/i,
  /open[- ]loop/i, /\bLLM\b/, /watermark/i, /Chief-of-Staff/i, /\btokens?\b/i, /\bpacket\b/i, /\bscout\b/i, /\boffers?\b/i,
  /\bradar\b/i, /\bautonomy\b/i, /\bdeck\b/i, /\bcharacters\b/, /\b[a-z]+_[a-z_]+\b/];

// ---- A small React, a clock, and a pretend Hermes ---------------------------------------------

function makeReact() {
  const Fragment = Symbol("Fragment");
  let instances = new Map();
  let nodes = new Map();
  let current = null;
  let seen = null;
  let effects = [];
  const state = { dirty: false };

  function createElement(type, props, ...children) {
    const next = Object.assign({}, props);
    const key = next.key === undefined ? null : next.key;
    delete next.key;
    if (children.length === 1) next.children = children[0];
    else if (children.length > 1) next.children = children;
    return { type, key, props: next };
  }

  function slot(make) {
    const inst = current;
    const idx = inst.cursor++;
    if (!(idx in inst.hooks)) inst.hooks[idx] = make();
    return inst.hooks[idx];
  }
  const changed = (a, b) => !a || !b || a.length !== b.length || a.some((v, i) => !Object.is(v, b[i]));

  const hooks = {
    useState(init) {
      const s = slot(() => ({ value: typeof init === "function" ? init() : init }));
      if (!s.set) {
        s.set = (next) => {
          const value = typeof next === "function" ? next(s.value) : next;
          if (!Object.is(value, s.value)) {
            s.value = value;
            state.dirty = true;
          }
        };
      }
      return [s.value, s.set];
    },
    useRef(init) { return slot(() => ({ current: init })); },
    useMemo(fn, deps) {
      const s = slot(() => ({ deps: null, value: undefined }));
      if (changed(s.deps, deps)) { s.value = fn(); s.deps = deps; }
      return s.value;
    },
    useCallback(fn) { return fn; },
    useEffect(fn, deps) {
      const s = slot(() => ({ deps: null, cleanup: null, effect: true }));
      if (deps === undefined || changed(s.deps, deps)) {
        s.deps = deps;
        effects.push(() => {
          if (typeof s.cleanup === "function") s.cleanup();
          s.cleanup = fn() || null;
        });
      }
    },
  };

  function fakeNode(at) {
    if (!nodes.has(at)) {
      nodes.set(at, {
        clientWidth: 0, scrollHeight: 0, style: {}, parentNode: null,
        focus() {}, querySelector() { return null; }, querySelectorAll() { return []; },
        getBoundingClientRect() { return { top: 100, bottom: 132, left: 300, right: 332, width: 32, height: 32 }; },
      });
    }
    return nodes.get(at);
  }

  function forget(at) {
    const inst = instances.get(at);
    if (!inst) return;
    inst.hooks.forEach((h) => { if (h && h.effect && typeof h.cleanup === "function") h.cleanup(); });
    instances.delete(at);
  }

  // A different component now sits here: it, and everything it drew, starts again.
  function drop(prefix) {
    for (const at of [...instances.keys()]) {
      if (at === prefix || at.startsWith(prefix + ".") || at.startsWith(prefix + ">")) forget(at);
    }
  }

  function render(node, at) {
    if (node == null || typeof node === "boolean") return null;
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) {
      return node.map((child, i) => render(child, at + "." + (child && child.key != null ? "k:" + child.key : i)));
    }
    if (node.type === Fragment) return render(node.props.children, at + ".f");
    if (typeof node.type === "function") {
      let inst = instances.get(at);
      if (inst && inst.type !== node.type) {
        drop(at);
        inst = null;
      }
      if (!inst) {
        inst = { type: node.type, hooks: [], cursor: 0 };
        instances.set(at, inst);
      }
      seen.add(at);
      const before = current;
      current = inst;
      inst.cursor = 0;
      const out = node.type(node.props);
      current = before;
      return render(out, at + ">");
    }
    const props = Object.assign({}, node.props);
    if (props.ref && typeof props.ref === "object") props.ref.current = fakeNode(at);
    delete props.ref;
    props.children = render(node.props.children, at + ".c");
    return { type: node.type, key: node.key, props };
  }

  function draw(root) {
    let tree = null;
    let guard = 0;
    do {
      state.dirty = false;
      seen = new Set();
      effects = [];
      tree = render(root, "root");
      // Only what was not drawn this time goes: something new may sit under an old one's address.
      for (const at of [...instances.keys()]) if (!seen.has(at)) forget(at);
      const run = effects;
      effects = [];
      run.forEach((fn) => fn());
      guard += 1;
    } while (state.dirty && guard < 60);
    assert.ok(guard < 60, "the page never stopped redrawing");
    return tree;
  }

  function unmount() { drop("root"); }

  return { React: { Fragment, createElement }, hooks, draw, unmount, state };
}

/** The page, mounted against a pretend Hermes that holds `data` and answers like the real one. */
async function mount(data, opts = {}) {
  const { tab = "", wide = false, hostDialogs = true, clipboard = null, storedTab = null, prepare = null, hq = false } = opts;
  const mini = makeReact();
  const { createElement } = mini.React;
  const registered = new Map();
  const calls = [];
  const failures = [];
  const holds = [];
  const storage = new Map();
  if (storedTab) storage.set("hq-pro-tab", storedTab);
  let clock = NOW;
  let timers = [];
  let timerSeq = 0;

  class FakeDate extends Date {
    constructor(...args) {
      if (args.length === 0) super(clock);
      else super(...args);
    }
    static now() { return clock; }
  }

  const copy = (value) => (value === undefined ? undefined : JSON.parse(JSON.stringify(value)));

  function answer(method, route, body) {
    const settings = data.status.settings;
    if (method === "GET" && route === "/overview") return copy(data);
    if (method === "PATCH" && route === "/settings") {
      const wasOn = !!data.status.enabled;
      Object.assign(settings, body);
      if (body.enabled !== undefined) data.status.enabled = !!body.enabled;
      // "tomorrow" is the next midnight on the Hermes clock; "" clears the pause.
      if (body.paused_until !== undefined) {
        settings.paused_until = body.paused_until === "tomorrow" ? "2026-03-05T00:00:00-06:00" : body.paused_until;
        data.status.paused_until = settings.paused_until || null;
      }
      const out = { ok: true, settings: copy(settings), status: copy(data.status) };
      // Turned on: Hermes starts one chat scan at once.
      if (!wasOn && data.status.enabled && data.firstScan) {
        data.check = { running: true, result: null, error: null };
        out.first_scan_started = true;
        out.status = copy(data.status);
      }
      return out;
    }
    if (method === "GET" && route === "/sweep") return { ok: true, check: copy(data.check) };
    if (method === "POST" && route === "/sweep") {
      data.check = { running: false, result: { ran: true, summary: "Checked: read 2 new messages, nothing new." }, error: null };
      return { ok: true, started: true };
    }
    if (method === "GET" && route === "/packet/preview") {
      return { ok: true, text: "Open: Waiting on the shelving quote (Acme).\nToday: standup at 9:00.", chars: 68, quiet: false };
    }
    if (method === "POST" && route === "/checkin") return { ok: true };
    let m = /^\/loops\/([^/]+)$/.exec(route);
    if (m && method === "PATCH") {
      const lp = data.loops.find((row) => row.id === decodeURIComponent(m[1]));
      if (body.snooze_hours) lp.status = "snoozed";
      for (const key of ["status", "title", "kind", "counterparty"]) if (body[key] !== undefined) lp[key] = body[key];
      if (body.due_at !== undefined) lp.due_at = body.due_at ? "2026-03-05T23:00:00Z" : null;
      return { ok: true, loop: copy(lp) };
    }
    if (method === "POST" && route === "/loops") {
      data.loops.push({ id: "lp_new", owner: "user", status: "open", detail: "", updated_at: "2026-03-04T20:00:00Z",
        kind: body.kind, title: body.title, counterparty: body.counterparty, due_at: body.due_at ? "2026-03-05T23:00:00Z" : null });
      return { ok: true, created: true };
    }
    if (method === "POST" && route === "/watches") {
      data.watches.push({ id: "wt_new", kind: body.kind, label: body.label, target: body.target, condition: {} });
      return { ok: true };
    }
    m = /^\/watches\/([^/]+)$/.exec(route);
    if (m && method === "DELETE") {
      data.watches = data.watches.filter((row) => row.id !== decodeURIComponent(m[1]));
      return { ok: true };
    }
    m = /^\/offers\/([^/]+)\/respond$/.exec(route);
    if (m && method === "POST") {
      data.pending_offers = data.pending_offers.filter((row) => row.id !== decodeURIComponent(m[1]));
      return { ok: true };
    }
    m = /^\/tasks\/([^/]+)\/(start|hide|unhide)$/.exec(route);
    if (m && method === "POST") {
      const card = data.deck_tasks.find((row) => row.card_id === decodeURIComponent(m[1]));
      card.status = m[2] === "start" ? "started" : m[2] === "unhide" ? "pending" : "hidden";
      return { ok: true };
    }
    m = /^\/taste\/([^/]+)$/.exec(route);
    if (m && method === "DELETE") {
      const row = data.taste.find((t) => t.topic_key === decodeURIComponent(m[1]));
      row.suppressed_until = null;
      row.consecutive_hides = 0;
      return { ok: true };
    }
    if (method === "POST" && route === "/calibration/reset") {
      data.calibration = body.category ? data.calibration.filter((row) => row.category !== body.category) : [];
      if (!body.category) data.taste.forEach((row) => { row.suppressed_until = null; row.consecutive_hides = 0; });
      return { ok: true };
    }
    throw new Error("the pretend Hermes has no answer for " + method + " " + route);
  }

  const pass = (tag) => ({ outlined, ghost, destructive, invert, size, prefix, suffix, children, ...rest }) =>
    createElement(tag, rest, children);
  const components = {
    Card: pass("div"), CardHeader: pass("div"), CardTitle: pass("h3"), CardDescription: pass("p"), CardContent: pass("div"),
    Badge: pass("span"), Button: pass("button"), Checkbox: pass("input"), Input: pass("input"), Label: pass("label"),
    Select: pass("select"), SelectOption: pass("option"), Toast: () => null,
  };
  if (hostDialogs) {
    components.Dialog = ({ open, children }) => (open ? createElement("div", { className: "hq-overlay" }, children) : null);
    components.DialogContent = ({ className, showCloseButton, children, ...rest }) =>
      createElement("div", { className: "hq-dialog", role: "dialog", "aria-modal": "true" },
        createElement("div", Object.assign({ className: "hq-dialog-body " + (className || "") }, rest), children));
    components.ConfirmDialog = ({ open, title, description, confirmLabel, cancelLabel, loading, onConfirm, onCancel }) =>
      (open
        ? createElement("div", { className: "hq-dialog hq-confirm", role: "dialog", "aria-modal": "true" },
            createElement("h2", null, title),
            createElement("p", null, description),
            createElement("button", { type: "button", onClick: onCancel }, cancelLabel),
            createElement("button", { type: "button", disabled: !!loading, onClick: onConfirm }, confirmLabel))
        : null);
  }

  const win = {
    innerWidth: wide ? 1200 : 390,
    innerHeight: 800,
    location: { hash: tab ? "#" + tab : "" },
    history: { replaceState(_state, _title, url) { win.location.hash = url; } },
    sessionStorage: {
      getItem: (key) => (storage.has(key) ? storage.get(key) : null),
      setItem: (key, value) => { storage.set(key, String(value)); },
    },
    addEventListener() {},
    removeEventListener() {},
    __HERMES_PLUGINS__: { register(name, Component) { registered.set(name, Component); } },
    // Hermes HQ sets this before the page's script runs.
    __HQ_HOST__: hq ? { theme() {}, bundleRan() {} } : undefined,
    __HERMES_PLUGIN_SDK__: {
      React: mini.React,
      hooks: Object.assign({}, mini.hooks, {
        useToast() { throw new Error("the page has its own bar at the bottom; it must not use the host's toast"); },
      }),
      components,
      utils: { cn: (...a) => a.filter(Boolean).join(" "), isoTimeAgo: () => "just now" },
      fetchJSON: async (url, options) => {
        const method = (options && options.method) || "GET";
        const body = options && options.body ? JSON.parse(options.body) : null;
        const route = url.replace(API, "");
        calls.push({ url, route, method, body });
        const held = holds.find((hold) => hold.method === method && route.startsWith(hold.route));
        if (held) await held.promise;
        const at = failures.findIndex((fail) => fail.method === method && route.startsWith(fail.route));
        if (at !== -1) {
          const fail = failures[at];
          if (!fail.always) failures.splice(at, 1);
          const error = new Error(fail.message);
          if (fail.status) error.status = fail.status;
          throw error;
        }
        return answer(method, route, body);
      },
    },
  };
  const sandbox = {
    window: win,
    document: {
      activeElement: null,
      body: { style: {} },
      documentElement: { style: { setProperty() {}, removeProperty() {} } },
      addEventListener() {},
      removeEventListener() {},
    },
    navigator: clipboard ? { clipboard } : {},
    Date: FakeDate,
    Promise,
    setTimeout: (fn, ms) => { timers.push({ id: ++timerSeq, at: clock + (ms || 0), fn }); return timerSeq; },
    clearTimeout: (id) => { timers = timers.filter((timer) => timer.id !== id); },
  };
  vm.runInNewContext(fs.readFileSync(bundlePath, "utf8"), sandbox, { filename: bundlePath });
  const Page = registered.get("hermes-hq-proactive");
  assert.equal(typeof Page, "function", "the page registers itself");

  const root = createElement(Page, null);
  const ui = {
    tree: null,
    calls,
    data,
    win,
    storage,
    draw() { ui.tree = mini.draw(root); return ui.tree; },
    /** Let every answer arrive and the page redraw until nothing more happens. */
    async settle() {
      for (let i = 0; i < 12; i += 1) {
        await new Promise((resolve) => setImmediate(resolve));
        if (mini.state.dirty) ui.draw();
      }
      return ui.tree;
    },
    /** Move the clock on, running whatever timers come due. */
    async tick(ms) {
      const until = clock + ms;
      for (;;) {
        const due = timers.filter((timer) => timer.at <= until).sort((a, b) => a.at - b.at)[0];
        if (!due) break;
        timers = timers.filter((timer) => timer !== due);
        clock = Math.max(clock, due.at);
        due.fn();
        await ui.settle();
      }
      clock = until;
      ui.draw();
      return ui.settle();
    },
    /** Make the next matching request fail. */
    fail(method, route, message = "Hermes said no.", always = false, status = 0) { failures.push({ method, route, message, always, status }); },
    /** Keep matching requests waiting until the returned function is called. */
    hold(method, route) {
      let release;
      const hold = { method, route, promise: new Promise((resolve) => { release = resolve; }) };
      holds.push(hold);
      return () => { holds.splice(holds.indexOf(hold), 1); release(); };
    },
    sent(method, route) { return calls.filter((call) => call.method === method && (!route || call.route.startsWith(route))); },
    unmount() { mini.unmount(); },
  };
  if (prepare) prepare(ui);
  ui.draw();
  await ui.settle();
  return ui;
}

// ---- Reading and pressing the drawn page -------------------------------------------------------

function raw(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(raw).join(" ");
  return raw(node.props && node.props.children);
}
const text = (node) => raw(node).replace(/\s+/g, " ").trim();

function all(node, pred, out = []) {
  if (node == null || typeof node !== "object") return out;
  if (Array.isArray(node)) { node.forEach((n) => all(n, pred, out)); return out; }
  if (pred(node)) out.push(node);
  all(node.props && node.props.children, pred, out);
  return out;
}

// Everything a person reads or a screen reader says: the text, and the labels on controls.
function words(tree) {
  const spoken = all(tree, (n) => !!n.props).flatMap((n) =>
    ["aria-label", "title", "placeholder", "aria-valuetext"].map((key) => n.props[key]).filter((v) => typeof v === "string"));
  return text(tree) + " " + spoken.join(" ");
}

const has = (n, name) => !!n.props && typeof n.props.className === "string" && n.props.className.split(/\s+/).includes(name);
const byClass = (tree, name) => all(tree, (n) => has(n, name));
const byRole = (tree, role) => all(tree, (n) => n.props && n.props.role === role);
const button = (tree, label) => all(tree, (n) => n.type === "button" && text(n) === label)[0];
const labelled = (tree, label) => all(tree, (n) => n.props && n.props["aria-label"] === label)[0];
const dialog = (tree) => byRole(tree, "dialog")[0];
const snack = (tree) => byClass(tree, "hq-pro-snack")[0];
const noJargon = (tree, where) => { for (const word of JARGON) assert.doesNotMatch(words(tree), word, `${where}: ${word}`); };

const event = () => ({
  preventDefault() {},
  currentTarget: { getBoundingClientRect: () => ({ top: 100, bottom: 132, left: 300, right: 332, width: 32, height: 32 }), parentNode: null, focus() {} },
  target: {},
});

async function press(ui, node, what = "the control") {
  assert.ok(node, `${what} is on the page`);
  assert.notEqual(node.props.disabled, true, `${what} can be pressed`);
  node.props.onClick(event());
  return ui.settle();
}

async function type(ui, node, value, what = "the box") {
  assert.ok(node, `${what} is on the page`);
  node.props.onChange({ target: { value } });
  return ui.settle();
}

/** Press an item of the menu that is open. */
async function choose(ui, label) {
  const item = all(byRole(ui.tree, "menu")[0], (n) => n.props && n.props.role === "menuitem" && text(n) === label)[0];
  return press(ui, item, `"${label}" in the menu`);
}

// ---- What the pretend Hermes holds --------------------------------------------------------------

function overviewOff() {
  return {
    status: {
      plugin: "hermes-hq-proactive", version, beta: true, enabled: false, autonomy_mode: "prep",
      quiet_hours_active: false, timezone: "America/Chicago", local_time: "14:00",
      budgets: { offers_used_24h: 0, offers_limit_24h: 6, interrupts_used_24h: 0, interrupts_limit_24h: 2,
        messages_used_24h: 1, messages_limit_24h: 3 },
      counts: { pending_offers: 0, open_loops: 0, snoozed_loops: 0, active_watches: 0, pending_tasks: 0 },
      last_check: null, brief_job: "off", midday_job: "off", next_checkin: null, last_checkin: null,
      inbox: { goes_to: "chat", state: "chat", to_chat: true, to_ideas: false,
        note: "The bot looks into what it finds and messages you in its chat." },
      settings: {
        enabled: false, autonomy_mode: "prep", quiet_start: "22:00", quiet_end: "08:00", brief_hour: 8,
        daily_offer_budget: 6, daily_interrupt_budget: 2, stale_waiting_days: 3, scan_lookback_hours: 72,
        max_context_loops: 3, daily_brief_enabled: true, finds_go_to: "chat", chat_lookup: true,
        daily_message_budget: 3, disabled_categories: [], morning_checkin: true, checkin_time: "08:00",
        checkin_days: "daily", midday_checkin: false, midday_time: "13:00", live_radar_hours: 0,
        scout_tools_enabled: true, scan_recent_chats: true, cli_read_enabled: false, cli_read_programs: ["gh", "gws", "spark"],
        watch_bots: [], in_turn_enabled: true, loop_radar_enabled: true, pattern_detection_enabled: false,
        idle_sweep_enabled: true, allow_llm_in_sweep: true, focus_note: "", skip_note: "",
      },
    },
    check: { running: false, result: null, error: null },
    brief: null, checkins: [], deck_tasks: [], taste: [], pending_offers: [], recent_offers: [], loops: [], watches: [],
    calibration: [], audit: [],
  };
}

function overviewOn() {
  const data = overviewOff();
  const st = data.status;
  st.enabled = true;
  st.settings.enabled = true;
  st.brief_job = "on";
  st.counts = { pending_offers: 4, open_loops: 3, snoozed_loops: 1, active_watches: 1, pending_tasks: 1 };
  st.last_check = { at: "2026-03-04T19:00:00Z", summary: "Checked: read 4 new messages in 1 chat, made 1 suggestion (sent to Tasks › Ideas)." };
  st.next_checkin = { at: "2026-03-05T08:00:00-06:00", slot: "morning", weekdays_only: false };
  st.last_checkin = { id: "ck_1", slot: "morning", started_at: "2026-03-04T14:00:00Z", outcome: "said",
    card_ids: ["pt-1111111111"], tool_calls: 3, blocked_calls: 0 };
  data.checkins = [
    { id: "ck_1", slot: "morning", local_date: "2026-03-04", trigger: "cron", started_at: "2026-03-04T14:00:00Z",
      finished_at: "2026-03-04T14:00:22Z", outcome: "said", tool_calls: 3, blocked_calls: 0, card_ids: ["pt-1111111111"] },
    { id: "ck_0", slot: "radar", local_date: "2026-03-03", trigger: "cron", started_at: "2026-03-03T20:00:00Z",
      finished_at: "2026-03-03T20:00:09Z", outcome: "quiet", tool_calls: 2, blocked_calls: 0, card_ids: [] },
  ];
  data.deck_tasks = [
    { card_id: "pt-1111111111", title: "Draft Tuesday standup notes", pitch: "Three open items overlap Tuesday's agenda.",
      source: "Calendar · Tue 09:00", icon: "draft", status: "pending", created_at: "2026-03-04T14:00:15Z" },
  ];
  data.pending_offers = [
    { id: "of_1", category: "prepared_draft", tier: 1, title: "Send the signed lease back", summary: "Due in about 5 h.",
      draft_content: "", delivered_to: "ideas", idea_id: "idea1", created_at: "2026-03-04T12:00:00Z" },
    { id: "of_2", category: "follow_up", tier: 2, title: "Gone quiet with Acme: the shelving quote",
      summary: "Nothing has moved on this for 4 days.", why: "Acme said the quote would come last week.",
      draft_content: "Hello, checking in on the shelving quote.", delivered_to: "page", created_at: "2026-03-04T12:00:00Z" },
    { id: "of_3", category: "next_step", tier: 1, title: "Check the train times for Saturday", summary: "You said you would look them up.",
      draft_content: "", delivered_to: "chat", said_at: "2026-03-04T18:00:00Z", created_at: "2026-03-04T17:00:00Z" },
    { id: "of_4", category: "next_step", tier: 1, title: "Compare the two venue quotes", summary: "Both quotes are in.",
      draft_content: "", delivered_to: "chat", said_at: null, created_at: "2026-03-04T19:30:00Z" },
  ];
  data.loops = [
    { id: "lp_1", kind: "waiting_on", owner: "external", title: "Waiting on the shelving quote", status: "open", counterparty: "Acme",
      due_at: null, detail: "", updated_at: "2026-03-01T12:00:00Z" },
    { id: "lp_2", kind: "follow_up", owner: "bot", title: "Check back on the venue options", status: "open", counterparty: "",
      due_at: "2026-03-06T23:00:00Z", detail: "", updated_at: "2026-03-03T12:00:00Z" },
    { id: "lp_3", kind: "commitment", owner: "user", title: "Renew the parking permit", status: "resolved", counterparty: "",
      due_at: null, detail: "", resolved_by: "scan", updated_at: "2026-03-03T12:00:00Z" },
    { id: "lp_4", kind: "commitment", owner: "user", title: "Order new shelf brackets", status: "dropped", counterparty: "",
      due_at: null, detail: "", resolved_by: "idea_dismissed", updated_at: "2026-03-03T11:00:00Z" },
    { id: "lp_5", kind: "commitment", owner: "user", title: "Send the signed lease back", status: "open", counterparty: "",
      due_at: "2026-03-02T23:00:00Z", detail: "It was asked for by Monday.", prep_artifact: "Signed copy attached, thank you.",
      updated_at: "2026-03-02T12:00:00Z" },
    { id: "lp_6", kind: "pre_event", owner: "user", title: "Book the dentist", status: "snoozed", counterparty: "",
      due_at: null, detail: "", snoozed_until: "2026-03-09T15:00:00Z", updated_at: "2026-03-02T10:00:00Z" },
  ];
  data.watches = [{ id: "wt_1", kind: "deadline", label: "Release freeze", target: "2026-03-10",
    condition: { at: "2026-03-10T23:00:00Z", warn_hours: 72 }, cooldown_hours: 12, last_triggered_at: null }];
  data.taste = [
    { topic_key: "tuesday-standup-notes", label: "Tuesday standup notes", category: "next_step", shown: 3, started: 2, hidden: 0,
      ignored: 0, consecutive_hides: 0, suppressed_until: null },
    { topic_key: "vendor-quote-follow-up", label: "Vendor quote follow-up", category: "follow_up", shown: 4, started: 0, hidden: 3,
      ignored: 1, consecutive_hides: 3, suppressed_until: "9999-12-31T00:00:00Z" },
  ];
  data.calibration = [
    { category: "follow_up", threshold: 0.7, accepted: 1, edited: 0, snoozed: 0, dismissed: 3, ignored: 4, auto_paused_until: null },
    { category: "next_step", threshold: 0.55, accepted: 0, edited: 0, snoozed: 0, dismissed: 0, ignored: 0, auto_paused_until: null },
    { category: "pre_event", threshold: 0.55, accepted: 0, edited: 0, snoozed: 0, dismissed: 3, ignored: 0,
      auto_paused_until: "2026-03-08T12:00:00Z" },
  ];
  const noted = ["the shelving quote", "the venue options", "the parking permit", "the shelf brackets", "the lease", "the dentist", "the train times"];
  data.audit = [
    { id: 30, event_type: "sweep_completed", summary: "Checked: made 1 suggestion.", tokens_used: 140, at: "2026-03-04T19:00:00Z", outcome: "completed" },
    { id: 29, event_type: "sweep_quiet", summary: "Checked: nothing new.", tokens_used: 0, at: "2026-03-04T18:00:00Z", outcome: "quiet" },
    { id: 28, event_type: "sweep_quiet", summary: "Checked: nothing new.", tokens_used: 0, at: "2026-03-04T17:00:00Z", outcome: "quiet" },
    { id: 27, event_type: "sweep_quiet", summary: "Checked: nothing new.", tokens_used: 0, at: "2026-03-04T16:00:00Z", outcome: "quiet" },
    { id: 26, event_type: "offer_created", summary: "New suggestion: Compare the two venue quotes", tokens_used: 0, at: "2026-03-04T15:30:00Z", outcome: "created" },
    { id: 25, event_type: "settings_updated", summary: "Changed: daytime live radar every 3 hours.", tokens_used: 0, at: "2026-03-04T15:00:00Z", outcome: "ok" },
    { id: 24, event_type: "scout_started", summary: "Started a Chief-of-Staff check-in in this bot's chat.", tokens_used: 0, at: "2026-03-04T14:00:00Z", outcome: "ok" },
    { id: 23, event_type: "fence_blocked_tool", summary: "Stopped 'send_message' in morning, which only reads.", tokens_used: 0, at: "2026-03-04T14:00:05Z", outcome: "blocked" },
    { id: 22, event_type: "live_radar_alert", summary: "Live radar alerted Bot Chat: The freeze is tomorrow", tokens_used: 0, at: "2026-03-04T13:00:00Z", outcome: "ok" },
    { id: 21, event_type: "calibration_reset", summary: "Reset calibration for follow_up.", tokens_used: 0, at: "2026-03-04T12:30:00Z", outcome: "ok" },
    { id: 20, event_type: "offer_answered", summary: "'Check the train times for Saturday' was accepted.", tokens_used: 0, at: "2026-03-04T12:00:00Z", outcome: "accepted" },
  ].concat(noted.map((what, i) => ({
    id: 19 - i, event_type: "loop_captured", summary: "Noted: " + what, tokens_used: 0, at: `2026-03-03T1${7 - i}:00:00Z`, outcome: "ok",
  })));
  return data;
}

// ---- Before it is on ----------------------------------------------------------------------------

test("brand new and off: one focused page, no tabs, plain words", async () => {
  const ui = await mount(overviewOff());
  const page = text(ui.tree);
  assert.match(page, /Proactivity Beta Off · Nothing is read, noted or sent/);
  assert.equal(byRole(ui.tree, "tab").length, 0);
  assert.match(page, /Keep track without the noise/);
  for (const point of ["Keeps track", "Speaks up", "Checks in each morning"]) assert.match(page, new RegExp(point));
  assert.match(page, /Read-only, always Nothing is sent, booked, paid, posted or deleted without you\./);
  assert.match(page, /Before you start Morning check-in/);
  assert.match(page, /Where it tells you/);
  assert.match(page, /First reads the last 3 days of your chats with this bot\./);
  assert.ok(button(ui.tree, "Turn On Proactivity"));
  // No numbered circles: each point has an icon tile.
  assert.equal(byClass(ui.tree, "is-point").every((row) => byClass(row, "hq-pro-tile").length === 1), true);
  // The dot is hollow and the tile is muted while it is off.
  assert.ok(has(byClass(byClass(ui.tree, "hq-pro-status")[0], "hq-pro-dot")[0], "is-hollow"));
  assert.ok(has(byClass(byClass(ui.tree, "hq-pro-hero")[0], "hq-pro-tile")[0], "is-muted"));
  noJargon(ui.tree, "off");
});

test("off: Turn On sends the two picks with the switch, in one request", async () => {
  const ui = await mount(overviewOff());
  await type(ui, labelled(ui.tree, "Morning check-in time"), "07:30", "the time pick");
  await type(ui, labelled(ui.tree, "Where it tells you"), "ideas", "the place pick");
  assert.equal(ui.sent("PATCH").length, 0, "nothing is saved until it is turned on");
  await press(ui, button(ui.tree, "Turn On Proactivity"), "Turn On");
  const saved = ui.sent("PATCH", "/settings");
  assert.equal(saved.length, 1);
  assert.deepEqual(saved[0].body, { checkin_time: "07:30", finds_go_to: "ideas", enabled: true });
  assert.match(text(snack(ui.tree)), /Proactivity is on\./);
  assert.equal(byRole(ui.tree, "tab").length, 4);
});

test("off on a wide page: a sample of what a check-in brings sits beside it", async () => {
  const wide = await mount(overviewOff(), { wide: true });
  assert.equal(byClass(wide.tree, "hq-pro-sample").length, 1);
  assert.equal(byClass(wide.tree, "hq-pro-sample")[0].props["aria-hidden"], "true");
  const narrow = await mount(overviewOff());
  assert.equal(byClass(narrow.tree, "hq-pro-sample").length, 0);
});

test("off with things from before: the four tabs stay, and Today offers to turn it back on", async () => {
  const data = overviewOn();
  data.status.enabled = false;
  data.status.settings.enabled = false;
  data.status.next_checkin = null;
  const ui = await mount(data);
  assert.deepEqual(byRole(ui.tree, "tab").map(text), ["Today", "Open Items 3", "History", "Settings"]);
  assert.match(text(ui.tree), /Keep track without the noise/);
  assert.ok(button(ui.tree, "Turn On Proactivity"));
  await press(ui, byRole(ui.tree, "tab")[1], "the Open Items tab");
  assert.match(text(ui.tree), /Waiting on the shelving quote/);
  noJargon(ui.tree, "off with history");
});

// ---- The header ---------------------------------------------------------------------------------

test("the switch at the top turns it off, and only the switch waits", async () => {
  const ui = await mount(overviewOn());
  const release = ui.hold("PATCH", "/settings");
  await press(ui, labelled(ui.tree, "Proactivity"), "the switch");
  const waiting = labelled(ui.tree, "Proactivity");
  assert.equal(waiting.props.role, "switch");
  assert.equal(waiting.props["aria-busy"], "true");
  assert.equal(waiting.props.disabled, true);
  // Nothing else on the page is held up.
  assert.notEqual(button(ui.tree, "Check In Now").props.disabled, true);
  assert.notEqual(button(ui.tree, "Copy & Done").props.disabled, true);
  release();
  await ui.settle();
  assert.deepEqual(ui.sent("PATCH", "/settings").map((call) => call.body), [{ enabled: false }]);
  assert.equal(labelled(ui.tree, "Proactivity").props["aria-checked"], false);
  assert.match(text(snack(ui.tree)), /Proactivity is off\./);
});

test("four tabs with counts, wired for the keyboard and remembered", async () => {
  const ui = await mount(overviewOn());
  const list = byRole(ui.tree, "tablist")[0];
  const tabs = byRole(list, "tab");
  // Today counts what waits on you (2) and the tasks it offered (1); Open Items counts what is open.
  assert.deepEqual(tabs.map(text), ["Today 3", "Open Items 3", "History", "Settings"]);
  assert.equal(byClass(tabs[1], "hq-pro-tab-alert").length, 1, "something is overdue");
  assert.equal(byClass(tabs[0], "hq-pro-tab-alert").length, 0);
  assert.deepEqual(tabs.map((tab) => tab.props["aria-selected"]), [true, false, false, false]);
  assert.deepEqual(tabs.map((tab) => tab.props.tabIndex), [0, -1, -1, -1]);
  for (const tab of tabs) assert.match(tab.props["aria-controls"], /^hq-pro-panel-/);
  const panel = byRole(ui.tree, "tabpanel")[0];
  assert.equal(panel.props.id, tabs[0].props["aria-controls"]);
  assert.equal(panel.props["aria-labelledby"], tabs[0].props.id);

  // Right moves on, Left moves back and wraps.
  tabs[0].props.onKeyDown(Object.assign(event(), { key: "ArrowRight" }));
  await ui.settle();
  assert.equal(byRole(ui.tree, "tab")[1].props["aria-selected"], true);
  assert.equal(ui.storage.get("hq-pro-tab"), "loops");
  assert.equal(ui.win.location.hash, "#loops");
  byRole(ui.tree, "tab")[1].props.onKeyDown(Object.assign(event(), { key: "ArrowLeft" }));
  await ui.settle();
  byRole(ui.tree, "tab")[0].props.onKeyDown(Object.assign(event(), { key: "ArrowLeft" }));
  await ui.settle();
  assert.equal(byRole(ui.tree, "tab")[3].props["aria-selected"], true);
  assert.equal(byRole(ui.tree, "tabpanel")[0].props.id, "hq-pro-panel-settings");

  // The address wins over what was remembered; what was remembered wins over Today.
  const fromHash = await mount(overviewOn(), { tab: "history", storedTab: "settings" });
  assert.equal(byRole(fromHash.tree, "tabpanel")[0].props.id, "hq-pro-panel-history");
  const fromStore = await mount(overviewOn(), { storedTab: "settings" });
  assert.equal(byRole(fromStore.tree, "tabpanel")[0].props.id, "hq-pro-panel-settings");
});

test("a host that keeps its own address in the hash is left alone", async () => {
  const ui = await mount(overviewOn());
  ui.win.location.hash = "#/plugins/hermes-hq-proactive";
  await press(ui, byRole(ui.tree, "tab")[2], "the History tab");
  assert.equal(ui.win.location.hash, "#/plugins/hermes-hq-proactive");
  assert.equal(ui.storage.get("hq-pro-tab"), "history");
});

test("the status line says the most pressing thing, in a fixed order", async () => {
  const status = async (change) => {
    const data = overviewOn();
    change(data);
    const ui = await mount(data);
    const line = byClass(ui.tree, "hq-pro-status")[0];
    const tile = byClass(byClass(ui.tree, "hq-pro-hero")[0], "hq-pro-tile")[0];
    return { ui, line: text(line), dot: byClass(line, "hq-pro-dot")[0].props.className, tile: tile.props.className, details: button(line, "Details") };
  };
  const everything = (data) => {
    data.status.brief_job = "degraded";
    data.status.last_checkin = Object.assign({}, data.status.last_checkin, { outcome: "running" });
    data.check.running = true;
    data.status.quiet_hours_active = true;
  };

  // 2. A check-in that could not be scheduled beats everything else that is going on.
  let got = await status(everything);
  assert.equal(got.line, "Hermes refused the morning timer Details");
  assert.match(got.dot, /is-orange/);
  assert.match(got.tile, /is-orange/);
  assert.ok(got.details);

  // 3. Then a check-in being written right now.
  got = await status((data) => { everything(data); data.status.brief_job = "on"; });
  assert.equal(got.line, "Checking in now…");
  assert.match(got.dot, /is-pulse/);

  // 4. Then scanning recent chats.
  got = await status((data) => { everything(data); data.status.brief_job = "on"; data.status.last_checkin.outcome = "said"; });
  assert.equal(got.line, "Scanning recent chats…");
  assert.match(got.dot, /is-pulse/);

  // 5. Then quiet hours.
  got = await status((data) => { data.status.quiet_hours_active = true; });
  assert.match(got.line, /^Quiet until 8[:.]00\s?(AM)? · Next check-in tomorrow, 8[:.]00/);
  assert.match(got.dot, /is-hollow/);
  assert.match(got.tile, /is-ink/);

  // 6. On, with a check-in ahead.
  got = await status(() => {});
  assert.match(got.line, /^On · Next check-in tomorrow, 8[:.]00/);
  assert.match(got.dot, /is-green/);
  assert.match(got.tile, /is-tint/);
  assert.equal(got.details, undefined);

  // 7. On, with no check-in but a heads-up: a choice, said as the app says it.
  const noCheckins = (data) => {
    data.status.settings.morning_checkin = false;
    data.status.settings.daily_brief_enabled = false;
    data.status.settings.midday_checkin = false;
    data.status.next_checkin = null;
  };
  got = await status((data) => { noCheckins(data); data.status.settings.evening_lookahead = true; });
  assert.equal(got.line, "On · Heads-ups only");
  assert.match(got.dot, /is-green/);
  got = await status((data) => {
    noCheckins(data);
    data.status.settings.evening_lookahead = false;
    data.status.settings.live_radar_hours = 3;
    data.status.settings.scout_tools_enabled = true;
  });
  assert.equal(got.line, "On · Heads-ups only");

  // 8. On, with none at all.
  const nothing = (data) => {
    noCheckins(data);
    data.status.settings.evening_lookahead = false;
    data.status.settings.live_radar_hours = 0;
  };
  got = await status(nothing);
  assert.equal(got.line, "On · No check-in scheduled");
  assert.match(got.dot, /is-orange/);

  // A morning check-in that is switched off cannot be "not scheduled".
  got = await status((data) => { nothing(data); data.status.brief_job = "degraded"; });
  assert.equal(got.line, "On · No check-in scheduled");

  // [proactivity-080] The app's order: schedule trouble comes before a pause, and a pause before
  // quiet hours. "Only on the Proactivity page" is a choice, not a missing check-in.
  const pausedTill = new Date(Date.now() + 3 * 3600 * 1000).toISOString();
  got = await status((data) => { data.status.brief_job = "degraded"; data.status.settings.paused_until = pausedTill; });
  assert.equal(got.line, "Hermes refused the morning timer Details");
  got = await status((data) => { data.status.quiet_hours_active = true; data.status.settings.paused_until = pausedTill; });
  assert.match(got.line, /^Paused /);
  got = await status((data) => { data.status.settings.finds_go_to = "page"; data.status.next_checkin = null; });
  assert.equal(got.line, "On · Only on the Proactivity page");
  assert.match(got.dot, /is-green/);
});

test("a Hermes that does not report the next check-in yet: the page works it out", async () => {
  const data = overviewOn();
  delete data.status.next_checkin;
  delete data.status.last_checkin;
  const ui = await mount(data);
  // 14:00 on the Hermes clock, a check-in at 08:00 every day.
  assert.match(text(byClass(ui.tree, "hq-pro-status")[0]), /^On · Next check-in tomorrow, 8[:.]00/);
});

test("Details explains a check-in that could not be scheduled, and tries again", async () => {
  const data = overviewOn();
  data.status.brief_job = "degraded";
  const ui = await mount(data);
  await press(ui, button(ui.tree, "Details"), "Details");
  const sheet = dialog(ui.tree);
  assert.match(text(sheet), /Hermes refused the morning timer/);
  assert.match(text(sheet), /Hermes refused to put it on its timer/);
  noJargon(sheet, "the schedule trouble sheet");
  await press(ui, button(sheet, "Try Again"), "Try Again");
  assert.deepEqual(ui.sent("PATCH", "/settings").map((call) => call.body), [{ morning_checkin: true }]);
});

// ---- Today --------------------------------------------------------------------------------------

test("Today on a phone: what needs you first, in a fixed order", async () => {
  const ui = await mount(overviewOn());
  const page = text(byRole(ui.tree, "tabpanel")[0]);
  const order = ["Chats scanned just now", "Waiting for you", "Coming up in the next check-in", "Sent to Tasks › Ideas", "Tasks it offered", "Recent check-ins"];
  const at = order.map((part) => page.indexOf(part));
  assert.equal(at.every((idx) => idx !== -1), true, JSON.stringify(at));
  assert.deepEqual(at.slice().sort((a, b) => a - b), at);
  assert.equal(byClass(ui.tree, "hq-pro-pulse").length, 1);
  assert.equal(byClass(ui.tree, "hq-pro-cols").length, 0);

  // The first card: when chats were last scanned, what it saw, and one clear check-in button.
  const pulse = byClass(ui.tree, "hq-pro-pulse")[0];
  assert.match(text(pulse), /Chats scanned just now Read 4 new messages in 1 chat/);
  assert.ok(button(pulse, "Check In Now"));
  assert.equal(button(pulse, "Look Now"), undefined, "no second competing button beside Check In Now");
  assert.equal(button(pulse, "Update Open Items"), undefined, "chat scan lives in Schedule and Open Items");
  assert.match(text(pulse), /Checks connected apps and posts in this bot's chat\./);
  assert.ok(labelled(pulse, "What the next check-in will see"));
  assert.equal(byClass(pulse, "hq-pro-flag").length, 0, "no warning chip when nothing is wrong");

  // Two cards wait: the time-sensitive one first.
  const cards = byClass(ui.tree, "hq-pro-find");
  assert.deepEqual(cards.map((card) => text(byClass(card, "hq-pro-find-title")[0])),
    ["Gone quiet with Acme: the shelving quote", "Check the train times for Saturday"]);
  assert.ok(has(cards[0], "is-urgent"));
  assert.match(text(cards[0]), /Follow-ups Time-sensitive/);
  assert.equal(has(cards[1], "is-urgent"), false);
  // One line of why, not three.
  assert.equal(byClass(cards[0], "hq-pro-note").length, 1);
  assert.match(text(cards[0]), /Acme said the quote would come last week\./);
  // Not said in the chat yet: Done (with the draft, Copy & Done) and Later.
  assert.ok(button(cards[0], "Copy & Done"));
  assert.ok(button(cards[0], "Later"));
  assert.ok(labelled(cards[0], "More for Gone quiet with Acme: the shelving quote"));
  // Said in the chat: was it worth saying?
  assert.deepEqual(all(cards[1], (n) => n.type === "button").map(text), ["Helpful", "Not helpful"]);
  // Where finds go is said only when it is not where you picked.
  assert.doesNotMatch(page, /The bot looks into what it finds and messages you in its chat\./);
  const moved = overviewOn();
  Object.assign(moved.status.inbox, { where: "page", note: "There is no chat to post in yet, so finds stay on this page." });
  const movedUi = await mount(moved);
  assert.equal(text(byRole(movedUi.tree, "tabpanel")[0]).split("There is no chat to post in yet").length - 1, 1);

  // The limit chip appears only when the limit is reached.
  const data = overviewOn();
  data.status.budgets.messages_used_24h = 3;
  const full = await mount(data);
  assert.equal(text(byClass(full.tree, "hq-pro-flag")[0]), "Daily limit reached");
  noJargon(ui.tree, "today");
});

test("Today on a wide page: the list, and a schedule card that stays beside it", async () => {
  const ui = await mount(overviewOn(), { wide: true });
  assert.equal(byClass(ui.tree, "hq-pro-pulse").length, 0);
  const cols = byClass(ui.tree, "hq-pro-cols")[0];
  const main = byClass(cols, "hq-pro-main")[0];
  const aside = all(cols, (n) => n.type === "aside")[0];
  assert.match(text(main), /Waiting for you 2/);
  assert.match(text(main), /Tasks it offered 1/);
  const side = text(aside);
  assert.match(side, /Next check-in Morning, in this bot's chat Tomorrow, 8[:.]00/);
  assert.match(side, /Daytime Heads-Ups Off/);
  assert.match(side, /Night-Before Heads-Up Only if something early tomorrow needs it\. 8[:.]30/);
  assert.match(side, /Quiet hours 10[:.]00\s?(PM)? – 8[:.]00/);
  assert.match(side, /Nudges Today Beyond scheduled check-ins\. 1 of 3/);
  assert.ok(button(aside, "Check In Now"));
  assert.equal(button(aside, "Look Now"), undefined);
  assert.match(side, /Checks connected apps and posts in this bot's chat\./);
  assert.match(side, /What the next check-in will see/);
  assert.match(side, /Chat scan Chats Scanned Just now · Read 4 new messages in 1 chat/);
  assert.ok(button(aside, "Update Open Items"));
  assert.match(side, /Update Open Items reads your 1:1 chats again\. Nothing is sent\./);
  assert.match(side, /Recent check-ins All activity Morning check-in just now Posted · 1 task · 3 things read/);
  noJargon(ui.tree, "today, wide");
});

test("all caught up: says so, and when the next check-in is", async () => {
  const data = overviewOn();
  data.pending_offers = [];
  data.deck_tasks = [];
  const ui = await mount(data);
  assert.match(text(ui.tree), /You're all caught up\. Next check-in tomorrow, 8[:.]00/);
  assert.equal(text(byRole(ui.tree, "tab")[0]), "Today");
});

test("Copy & Done copies first; nothing is recorded when the copy fails", async () => {
  const refused = await mount(overviewOn(), { clipboard: { writeText: () => Promise.reject(new Error("denied")) } });
  await press(refused, button(refused.tree, "Copy & Done"), "Copy & Done");
  assert.equal(refused.sent("POST").length, 0, "nothing is recorded when the copy did not happen");
  assert.match(text(snack(refused.tree)), /Couldn't copy it/);
  assert.ok(has(snack(refused.tree), "is-error"));

  const copied = [];
  const ui = await mount(overviewOn(), { clipboard: { writeText: (value) => { copied.push(value); return Promise.resolve(); } } });
  const release = ui.hold("POST", "/offers/");
  await press(ui, button(ui.tree, "Copy & Done"), "Copy & Done");
  assert.deepEqual(copied, ["Hello, checking in on the shelving quote."]);
  // The card leaves at once with an Undo bar; the POST waits for the 5-second Undo window.
  assert.deepEqual(byClass(ui.tree, "hq-pro-find").map((card) => text(byClass(card, "hq-pro-find-title")[0])),
    ["Check the train times for Saturday"]);
  assert.match(text(snack(ui.tree)), /Copied and marked done/);
  assert.ok(button(snack(ui.tree), "Undo"), "suggestion response offers Undo");
  assert.equal(ui.sent("POST", "/offers/").length, 0, "held until Undo window closes");
  await ui.tick(5000);
  release();
  await ui.settle();
  const posts = ui.sent("POST", "/offers/");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].route, "/offers/of_2/respond");
  assert.deepEqual(posts[0].body, { action: "edited_accept", snooze_hours: 24 });
});

test("tapping Undo within 5 seconds cancels a suggestion answer and puts the card back", async () => {
  const ui = await mount(overviewOn());
  await press(ui, button(ui.tree, "Not helpful"), "Not helpful");
  assert.equal(byClass(ui.tree, "hq-pro-find").length, 1);
  assert.equal(ui.sent("POST", "/offers/").length, 0);
  await press(ui, button(snack(ui.tree), "Undo"), "Undo");
  assert.equal(byClass(ui.tree, "hq-pro-find").length, 2, "the card is back immediately");
  await ui.tick(6000);
  assert.equal(ui.sent("POST", "/offers/").length, 0, "nothing was ever sent to Hermes");
});

test("a find that will not save comes back, with a plain reason", async () => {
  const ui = await mount(overviewOn(), { clipboard: { writeText: () => Promise.resolve() } });
  ui.fail("POST", "/offers/", "Hermes is restarting.");
  await press(ui, button(ui.tree, "Copy & Done"), "Copy & Done");
  await ui.tick(5000);
  assert.equal(byClass(ui.tree, "hq-pro-find").length, 2, "the card is back");
  assert.match(text(snack(ui.tree)), /Hermes is restarting\./);
});

test("Later opens a menu of three, and each says how long", async () => {
  const ui = await mount(overviewOn());
  await press(ui, button(ui.tree, "Later"), "Later");
  const menu = byRole(ui.tree, "menu")[0];
  assert.deepEqual(byRole(menu, "menuitem").map(text), ["Tomorrow", "In 3 days", "Next week"]);
  await choose(ui, "In 3 days");
  assert.equal(byRole(ui.tree, "menu").length, 0, "the menu closes");
  assert.match(text(snack(ui.tree)), /Put off\. Back in 3 days\./);
  await ui.tick(5000);
  assert.deepEqual(ui.sent("POST", "/offers/of_2/respond").map((call) => call.body), [{ action: "snooze", snooze_hours: 72 }]);

  const other = await mount(overviewOn());
  await press(other, labelled(other.tree, "More for Gone quiet with Acme: the shelving quote"), "the ⋯ button");
  await choose(other, "Dismiss");
  await other.tick(5000);
  assert.deepEqual(other.sent("POST", "/offers/of_2/respond").map((call) => call.body), [{ action: "dismiss", snooze_hours: 24 }]);
});

test("a find the bot already said: Helpful or Not helpful", async () => {
  const ui = await mount(overviewOn());
  await press(ui, button(ui.tree, "Helpful"), "Helpful");
  await ui.tick(5000);
  assert.deepEqual(ui.sent("POST", "/offers/of_3/respond").map((call) => call.body), [{ action: "accept", snooze_hours: 24 }]);
  const other = await mount(overviewOn());
  await press(other, button(other.tree, "Not helpful"), "Not helpful");
  await other.tick(5000);
  assert.deepEqual(other.sent("POST", "/offers/of_3/respond").map((call) => call.body), [{ action: "dismiss", snooze_hours: 24 }]);
});

test("finds that need nothing from you are folded away, and can be removed", async () => {
  const ui = await mount(overviewOn());
  const quiet = byClass(ui.tree, "hq-pro-quiet")[0];
  assert.match(text(quiet), /Coming up in the next check-in 1 Sent to Tasks › Ideas 1/);
  assert.equal(byClass(quiet, "hq-pro-mini").length, 0, "folded to start with");
  const fold = all(quiet, (n) => n.type === "button" && /Coming up/.test(text(n)))[0];
  assert.equal(fold.props["aria-expanded"], false);
  await press(ui, fold, "the fold");
  const rows = byClass(ui.tree, "hq-pro-mini");
  assert.deepEqual(rows.map((row) => text(byClass(row, "hq-pro-mini-title")[0])), ["Compare the two venue quotes"]);
  await press(ui, button(rows[0], "Remove"), "Remove");
  await ui.tick(5000);
  assert.deepEqual(ui.sent("POST", "/offers/of_4/respond").map((call) => call.body), [{ action: "dismiss", snooze_hours: 24 }]);
});

test("a task it offered: Hide, or mark it already started; only that card waits", async () => {
  const ui = await mount(overviewOn());
  const card = byClass(ui.tree, "hq-pro-task")[0];
  assert.match(text(card), /Draft Tuesday standup notes Three open items overlap Tuesday's agenda\. Calendar · Tue 09:00 Waiting in this bot's chat Hide/);
  assert.doesNotMatch(text(card), /1 of 1/, "single task hides redundant 1 of 1 counter");
  const release = ui.hold("POST", "/tasks/");
  await press(ui, button(card, "Hide"), "Hide");
  const hide = all(byClass(ui.tree, "hq-pro-task")[0], (n) => n.type === "button" && n.props["aria-busy"] === "true")[0];
  assert.ok(hide, "the Hide button shows it is waiting");
  assert.equal(hide.props.disabled, true);
  assert.notEqual(button(ui.tree, "Copy & Done").props.disabled, true, "other cards are not held up");
  assert.notEqual(labelled(ui.tree, "Proactivity").props.disabled, true);
  release();
  await ui.settle();
  assert.deepEqual(ui.sent("POST", "/tasks/").map((call) => call.route), ["/tasks/pt-1111111111/hide"]);
  assert.equal(text(snack(ui.tree)), "Hidden · Fewer like this Undo");
  assert.equal(byClass(ui.tree, "hq-pro-task").length, 0);

  const other = await mount(overviewOn());
  await press(other, labelled(other.tree, "More for Draft Tuesday standup notes"), "the ⋯ button");
  await choose(other, "Mark Already Started");
  assert.deepEqual(other.sent("POST", "/tasks/").map((call) => call.route), ["/tasks/pt-1111111111/start"]);
});

test("Check In Now starts one; Update Open Items in Schedule scans chats and says what it saw", async () => {
  const ui = await mount(overviewOn());
  await press(ui, button(ui.tree, "Check In Now"), "Check In Now");
  assert.equal(ui.sent("POST", "/checkin").length, 1);
  assert.match(text(snack(ui.tree)), /Check-in started\. Look in this bot's chat\./);

  await press(ui, labelled(ui.tree, "Schedule details"), "the first card");
  const sheet = dialog(ui.tree);
  assert.match(text(sheet), /Chat scan Chats Scanned Just now/);
  await press(ui, button(sheet, "Update Open Items"), "Update Open Items");
  assert.equal(ui.sent("POST", "/sweep").length, 1);
  assert.match(text(byClass(ui.tree, "hq-pro-status")[0]), /Scanning recent chats…/);
  assert.match(text(byClass(ui.tree, "hq-pro-pulse")[0]), /This can take a minute/);
  await ui.tick(900);
  assert.equal(ui.sent("GET", "/sweep").length, 1);
  assert.match(text(snack(ui.tree)), /Read 2 new messages, nothing new\./);
  assert.match(text(byClass(ui.tree, "hq-pro-status")[0]), /^On · /);
});

test("Open Items offers a quiet Update Open Items link right under the list", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  const scan = button(ui.tree, "Update Open Items");
  assert.ok(scan);
  assert.match(text(ui.tree), /Update Open Items · Nothing is sent\./);
  await press(ui, scan, "Update Open Items");
  assert.equal(ui.sent("POST", "/sweep").length, 1);
  assert.ok(button(ui.tree, "Scanning recent chats…").props.disabled);
  await ui.tick(900);
  assert.match(text(snack(ui.tree)), /Read 2 new messages, nothing new\./);
});

test("a check-in being written is watched until it is done", async () => {
  const data = overviewOn();
  data.status.last_checkin.outcome = "running";
  const ui = await mount(data);
  assert.equal(button(ui.tree, "Check In Now").props.disabled, true, "one check-in at a time");
  const before = ui.sent("GET", "/overview").length;
  await ui.tick(4000);
  assert.equal(ui.sent("GET", "/overview").length, before + 1);
  data.status.last_checkin.outcome = "said";
  await ui.tick(4000);
  assert.match(text(byClass(ui.tree, "hq-pro-status")[0]), /^On · /);
  const after = ui.sent("GET", "/overview").length;
  await ui.tick(12000);
  assert.equal(ui.sent("GET", "/overview").length, after, "it stops asking once the check-in is done");
});

test("what the next check-in will see: a sheet you can read and copy", async () => {
  const copied = [];
  const ui = await mount(overviewOn(), { clipboard: { writeText: (value) => { copied.push(value); return Promise.resolve(); } } });
  await press(ui, labelled(ui.tree, "What the next check-in will see"), "the eye button");
  assert.equal(ui.sent("GET", "/packet/preview").length, 1);
  const sheet = dialog(ui.tree);
  assert.equal(sheet.props["aria-modal"], "true");
  assert.match(text(sheet), /What the next check-in will see/);
  assert.match(text(byClass(sheet, "hq-pro-well")[0]), /Open: Waiting on the shelving quote \(Acme\)\. Today: standup at 9:00\./);
  assert.doesNotMatch(text(sheet), /68/, "no count of how long the text is");
  noJargon(sheet, "the preview sheet");
  await press(ui, button(sheet, "Copy"), "Copy");
  assert.equal(copied.length, 1);
  await press(ui, button(dialog(ui.tree), "Done"), "Done");
  assert.equal(dialog(ui.tree), undefined);
});

test("the schedule opens in a sheet from the first card", async () => {
  const ui = await mount(overviewOn());
  await press(ui, labelled(ui.tree, "Schedule details"), "the first card");
  const sheet = dialog(ui.tree);
  assert.match(text(sheet), /Schedule Next check-in/);
  assert.match(text(sheet), /Nudges Today Beyond scheduled check-ins\. 1 of 3/);
  noJargon(sheet, "the schedule sheet");
  await press(ui, button(sheet, "Change in Settings"), "Change in Settings");
  assert.equal(dialog(ui.tree), undefined);
  assert.equal(byRole(ui.tree, "tabpanel")[0].props.id, "hq-pro-panel-settings");
});

// ---- Open Items ---------------------------------------------------------------------------------

const itemTitles = (tree) => byClass(tree, "hq-pro-item").map((row) => text(byClass(row, "hq-pro-item-title")[0]));

test("Open Items: one filter bar, and rows like a reminders list", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  const bar = byClass(ui.tree, "hq-pro-filterbar")[0];
  const chips = byRole(bar, "radio");
  assert.deepEqual(chips.map(text), ["Open 3", "Snoozed 1", "Closed 2"]);
  assert.deepEqual(chips.map((chip) => chip.props["aria-checked"]), [true, false, false]);
  assert.ok(labelled(bar, "Add"));
  // No form sits in the list: adding and editing happen in sheets.
  assert.equal(all(ui.tree, (n) => ["input", "textarea", "select", "form"].includes(n.type)).length, 0);

  // Overdue first, then what is due soonest, then the rest.
  assert.deepEqual(itemTitles(ui.tree), ["Send the signed lease back", "Check back on the venue options", "Waiting on the shelving quote"]);
  const rows = byClass(ui.tree, "hq-pro-item");
  assert.ok(has(rows[0], "is-overdue"));
  assert.match(text(rows[0]), /Overdue · Mar 2 Said I would It was asked for by Monday\./);
  assert.ok(has(byClass(rows[0], "hq-pro-due")[0], "is-red"));
  assert.match(text(rows[1]), /The bot said it would/);
  assert.match(text(rows[2]), /Waiting on someone · with Acme/);
  const tick = byRole(rows[2], "checkbox")[0];
  assert.equal(tick.props["aria-label"], "Mark Waiting on the shelving quote done");
  assert.equal(tick.props["aria-checked"], false);

  await press(ui, byRole(ui.tree, "radio")[1], "Snoozed");
  assert.deepEqual(itemTitles(ui.tree), ["Book the dentist"]);
  assert.match(text(byClass(ui.tree, "hq-pro-item")[0]), /Back Mon, Mar 9/);

  await press(ui, byRole(ui.tree, "radio")[2], "Closed");
  const closed = byClass(ui.tree, "hq-pro-item");
  assert.match(text(closed[0]), /Renew the parking permit Done · closed by a look through your chats, which saw it was done Reopen/);
  assert.match(text(closed[1]), /Order new shelf brackets Dropped · closed by you, by dismissing it in Tasks › Ideas Reopen/);
  assert.equal(byRole(closed[0], "checkbox").length, 0);
  await press(ui, button(closed[0], "Reopen"), "Reopen");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_3").map((call) => call.body), [{ status: "open" }]);
  noJargon(ui.tree, "open items");
});

test("ticking an item marks it done at once, and Undo opens it again", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  const release = ui.hold("PATCH", "/loops/lp_1");
  const row = byClass(ui.tree, "hq-pro-item")[2];
  await press(ui, byRole(row, "checkbox")[0], "the circle");
  // Gone from Open before Hermes has answered, and the count with it.
  assert.deepEqual(itemTitles(ui.tree), ["Send the signed lease back", "Check back on the venue options"]);
  assert.equal(text(byRole(ui.tree, "radio")[0]), "Open 2");
  // The other rows can still be ticked while this one saves.
  assert.equal(byRole(ui.tree, "checkbox").every((box) => box.props.disabled !== true), true);
  release();
  await ui.settle();
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_1").map((call) => call.body), [{ status: "resolved" }]);

  const bar = snack(ui.tree);
  assert.equal(text(bar), "Marked done Undo");
  await press(ui, button(bar, "Undo"), "Undo");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_1").map((call) => call.body), [{ status: "resolved" }, { status: "open" }]);
  assert.equal(itemTitles(ui.tree).includes("Waiting on the shelving quote"), true);
  assert.match(text(snack(ui.tree)), /Open again/);
});

test("the Undo bar goes after five seconds; a plain note after less", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  await press(ui, byRole(byClass(ui.tree, "hq-pro-item")[2], "checkbox")[0], "the circle");
  await ui.tick(4900);
  assert.ok(button(snack(ui.tree), "Undo"));
  await ui.tick(200);
  assert.equal(snack(ui.tree), undefined);
});

test("an item that will not save goes back on the list", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  ui.fail("PATCH", "/loops/lp_1", "Hermes is restarting.");
  await press(ui, byRole(byClass(ui.tree, "hq-pro-item")[2], "checkbox")[0], "the circle");
  assert.equal(itemTitles(ui.tree).includes("Waiting on the shelving quote"), true);
  assert.match(text(snack(ui.tree)), /Hermes is restarting\./);
  assert.equal(button(snack(ui.tree), "Undo"), undefined);
});

test("an item opens in a sheet: read it, edit it, put it off, drop it", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  // The row moves as its date changes, so it is found by its name.
  const open = () => press(ui, byClass(byClass(ui.tree, "hq-pro-item").find((row) => /signed lease/.test(text(row))), "hq-pro-item-main")[0], "the row");
  await open();
  let sheet = dialog(ui.tree);
  assert.match(text(sheet), /Item It was asked for by Monday\. Signed copy attached, thank you\./);
  // Kind is four pills with icons, not a pop-up list.
  assert.equal(all(sheet, (n) => n.type === "select").length, 0);
  const kinds = byRole(labelled(sheet, "Kind"), "radio");
  assert.deepEqual(kinds.map(text), ["Waiting on", "Follow up", "Get ready", "Said I would"]);
  assert.equal(kinds.every((chip) => byClass(chip, "hq-pro-icon").length === 1), true);
  assert.equal(kinds[3].props["aria-checked"], true);
  // The date it has now is a pill that can be taken off.
  assert.match(text(byClass(sheet, "hq-pro-datechip")[0]), /Mon, Mar 2/);
  assert.equal(button(sheet, "Save").props.disabled, true, "nothing to save yet");

  await type(ui, labelled(dialog(ui.tree), "Title"), "Send the signed lease back today");
  await press(ui, all(dialog(ui.tree), (n) => n.props && n.props.role === "radio" && text(n) === "Tomorrow")[0], "Tomorrow");
  await type(ui, labelled(dialog(ui.tree), "With whom"), "Acme");
  await press(ui, button(dialog(ui.tree), "Save"), "Save");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_5").map((call) => call.body),
    [{ title: "Send the signed lease back today", counterparty: "Acme", due_at: "tomorrow" }]);
  assert.equal(dialog(ui.tree), undefined, "the sheet closes once it is saved");

  // Taking the date off sends an empty one; picking a day sends that day.
  await open();
  await press(ui, labelled(dialog(ui.tree), "Remove the date"), "the ✕ on the date");
  assert.equal(byClass(dialog(ui.tree), "hq-pro-datechip").length, 0);
  await press(ui, button(dialog(ui.tree), "Save"), "Save");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_5")[1].body, { due_at: "" });

  await open();
  await press(ui, all(dialog(ui.tree), (n) => n.props && n.props.role === "radio" && text(n) === "Pick…")[0], "Pick…");
  const day = all(dialog(ui.tree), (n) => n.type === "input" && n.props.type === "date")[0];
  assert.equal(day.props.min, "2026-03-04");
  await type(ui, day, "2026-03-20");
  assert.match(text(byClass(dialog(ui.tree), "hq-pro-datechip")[0]), /Fri, Mar 20/);
  await press(ui, button(dialog(ui.tree), "Save"), "Save");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_5")[2].body, { due_at: "2026-03-20" });

  // Later: three pills in the sheet.
  await open();
  await press(ui, button(dialog(ui.tree), "Later"), "Later");
  const later = byRole(labelled(dialog(ui.tree), "Bring it back"), "radio");
  assert.deepEqual(later.map(text), ["Tomorrow", "In 3 days", "Next week"]);
  await press(ui, later[2], "Next week");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_5")[3].body, { snooze_hours: 168 });
  assert.equal(text(snack(ui.tree)), "Put off. Back next week Undo");
  await press(ui, button(snack(ui.tree), "Undo"), "Undo");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_5")[4].body, { status: "open" });

  // Drop, with a way back.
  await open();
  noJargon(dialog(ui.tree), "the item sheet");
  await press(ui, button(dialog(ui.tree), "Drop Item"), "Drop Item");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_5")[5].body, { status: "dropped" });
  assert.equal(text(snack(ui.tree)), "Dropped Undo");
  await press(ui, button(snack(ui.tree), "Undo"), "Undo");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_5")[6].body, { status: "open" });
});

test("a closed item opens to read, with Reopen", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  await press(ui, byRole(ui.tree, "radio")[2], "Closed");
  await press(ui, byClass(byClass(ui.tree, "hq-pro-item")[0], "hq-pro-item-main")[0], "the row");
  const sheet = dialog(ui.tree);
  assert.match(text(sheet), /Renew the parking permit Done · closed by a look through your chats, which saw it was done\./);
  assert.equal(all(sheet, (n) => n.type === "input").length, 0);
  await press(ui, button(sheet, "Reopen"), "Reopen");
  assert.deepEqual(ui.sent("PATCH", "/loops/lp_3").map((call) => call.body), [{ status: "open" }]);
  assert.equal(dialog(ui.tree), undefined);
});

test("adding an item happens in a sheet", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  await press(ui, labelled(ui.tree, "Add"), "Add");
  assert.deepEqual(byRole(byRole(ui.tree, "menu")[0], "menuitem").map(text), ["New item", "Something to watch"]);
  await choose(ui, "New item");
  let sheet = dialog(ui.tree);
  assert.match(text(sheet), /New open item What is open Kind/);
  assert.equal(button(sheet, "Add Item").props.disabled, true, "it needs a title");
  await type(ui, labelled(sheet, "What is open"), "  Call the plumber  ");
  await press(ui, all(dialog(ui.tree), (n) => n.props && n.props.role === "radio" && text(n) === "Said I would")[0], "Said I would");
  await press(ui, all(dialog(ui.tree), (n) => n.props && n.props.role === "radio" && text(n) === "Next week")[0], "Next week");
  noJargon(dialog(ui.tree), "the add item sheet");
  await press(ui, button(dialog(ui.tree), "Add Item"), "Add Item");
  assert.deepEqual(ui.sent("POST", "/loops").map((call) => call.body),
    [{ kind: "commitment", title: "Call the plumber", due_at: "next week", counterparty: "" }]);
  assert.equal(dialog(ui.tree), undefined);
  assert.equal(itemTitles(ui.tree).includes("Call the plumber"), true);
});

test("something to watch: three kinds, each with its own few questions", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  const open = async () => { await press(ui, button(ui.tree, "Watch"), "+ Watch"); return dialog(ui.tree); };
  let sheet = await open();
  const kinds = byRole(labelled(sheet, "What to watch"), "radio");
  assert.deepEqual(kinds.map((card) => text(byClass(card, "hq-pro-option-title")[0])), ["A date", "A file changing", "On repeat"]);
  assert.equal(kinds.every((card) => byClass(card, "hq-pro-tile").length === 1), true);
  assert.equal(button(sheet, "Start Watching").props.disabled, true);

  // A date: the day, and how long before to say so.
  await type(ui, labelled(sheet, "Name"), "Release freeze");
  assert.equal(button(dialog(ui.tree), "Start Watching").props.disabled, true, "a date watch needs its date");
  await press(ui, all(dialog(ui.tree), (n) => n.props && n.props.role === "radio" && text(n) === "Tomorrow")[0], "Tomorrow");
  assert.deepEqual(byRole(labelled(dialog(ui.tree), "Remind me"), "radio").map(text), ["On the day", "1 day before", "3 days before", "1 week before"]);
  await press(ui, byRole(labelled(dialog(ui.tree), "Remind me"), "radio")[2], "3 days before");
  noJargon(dialog(ui.tree), "the add watch sheet");
  await press(ui, button(dialog(ui.tree), "Start Watching"), "Start Watching");
  assert.deepEqual(ui.sent("POST", "/watches")[0].body, { kind: "deadline", label: "Release freeze", target: "tomorrow", warn_hours: 72 });
  assert.equal(dialog(ui.tree), undefined);

  // On repeat: how often.
  sheet = await open();
  await press(ui, byRole(labelled(sheet, "What to watch"), "radio")[2], "On repeat");
  await type(ui, labelled(dialog(ui.tree), "Name"), "Check the backups");
  assert.deepEqual(byRole(labelled(dialog(ui.tree), "How often"), "radio").map(text), ["Every day", "Every 2 days", "Every week", "Every month"]);
  await press(ui, byRole(labelled(dialog(ui.tree), "How often"), "radio")[3], "Every month");
  await press(ui, button(dialog(ui.tree), "Start Watching"), "Start Watching");
  assert.deepEqual(ui.sent("POST", "/watches")[1].body, { kind: "custom_timer", label: "Check the backups", target: "", every_hours: 720 });

  // A file: where it is.
  sheet = await open();
  await press(ui, byRole(labelled(sheet, "What to watch"), "radio")[1], "A file changing");
  await type(ui, labelled(dialog(ui.tree), "Name"), "The launch plan");
  assert.equal(button(dialog(ui.tree), "Start Watching").props.disabled, true, "a file watch needs its file");
  await type(ui, labelled(dialog(ui.tree), "File on this Hermes"), "/Users/me/notes/plan.md");
  await press(ui, button(dialog(ui.tree), "Start Watching"), "Start Watching");
  assert.deepEqual(ui.sent("POST", "/watches")[2].body, { kind: "file_change", label: "The launch plan", target: "/Users/me/notes/plan.md" });
});

test("things to watch: what and when, and Stop Watching can be undone", async () => {
  const ui = await mount(overviewOn(), { tab: "loops" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^Things to watch/.test(text(n)))[0];
  assert.match(text(group), /Things to watch 1 Watch Release freeze Tue, Mar 10 · reminds you 3 days before/);
  assert.equal(byClass(group, "hq-pro-tile").length, 1);
  await press(ui, labelled(ui.tree, "More for Release freeze"), "the ⋯ button");
  await choose(ui, "Stop Watching");
  assert.deepEqual(ui.sent("DELETE", "/watches/").map((call) => call.route), ["/watches/wt_1"]);
  assert.match(text(ui.tree), /Nothing is being watched\./);
  assert.equal(text(snack(ui.tree)), "Stopped watching Undo");
  await press(ui, button(snack(ui.tree), "Undo"), "Undo");
  assert.deepEqual(ui.sent("POST", "/watches").map((call) => call.body),
    [{ kind: "deadline", label: "Release freeze", target: "2026-03-10T23:00:00Z", warn_hours: 72, cooldown_hours: 12 }]);
});

test("Open Items on a wide page: the list, with things to watch beside it", async () => {
  const ui = await mount(overviewOn(), { tab: "loops", wide: true });
  const cols = byClass(ui.tree, "hq-pro-cols")[0];
  assert.match(text(byClass(cols, "hq-pro-main")[0]), /Send the signed lease back/);
  assert.match(text(all(cols, (n) => n.type === "aside")[0]), /^Things to watch 1/);
});

// ---- History ------------------------------------------------------------------------------------

test("History shows what it learned about topics and about kinds, together", async () => {
  const ui = await mount(overviewOn(), { tab: "history" });
  const cards = byClass(ui.tree, "hq-pro-learn");
  // What is paused or hidden comes first; then the rest. Topics and kinds are both here.
  assert.deepEqual(cards.map((card) => text(byClass(card, "hq-pro-learn-title")[0])),
    ["Vendor quote follow-up", "Getting ready for something", "Tuesday standup notes", "Follow-ups"]);
  assert.deepEqual(cards.map((card) => text(byClass(card, "hq-pro-learn-status")[0])),
    ["Hidden", "Paused until Mar 8", "Prioritized", "Suggested less"]);
  // Only the numbers that are not zero.
  assert.deepEqual(byClass(cards[0], "hq-pro-metric").map(text), ["Hidden 3", "Unanswered 1"]);
  assert.deepEqual(byClass(cards[2], "hq-pro-metric").map(text), ["Started 2"]);
  assert.deepEqual(byClass(cards[3], "hq-pro-metric").map(text), ["Taken up 1", "Dismissed 3", "Unanswered 4"]);
  // The reason is one tap away.
  assert.equal(byClass(cards[0], "hq-pro-learn-reason").length, 0);
  await press(ui, byClass(cards[0], "hq-pro-learn-main")[0], "the card");
  assert.equal(text(byClass(byClass(ui.tree, "hq-pro-learn")[0], "hq-pro-learn-reason")[0]), "Skipped from now on, because you asked never to see it.");
  // The kinds it has nothing on yet are one folded line.
  const rest = all(ui.tree, (n) => n.type === "button" && /other kind/.test(text(n)))[0];
  assert.equal(text(rest), "1 other kind · suggested as usual");
  await press(ui, rest, "the fold");
  assert.equal(text(byClass(ui.tree, "hq-pro-fold-text")[0]), "Next steps");

  // Allow Again: a topic is let back in by its own address, a kind by its name.
  assert.deepEqual(byClass(ui.tree, "hq-pro-learn").map((card) => !!button(card, "Allow Again")), [true, true, false, false]);
  await press(ui, button(byClass(ui.tree, "hq-pro-learn")[0], "Allow Again"), "Allow Again");
  assert.deepEqual(ui.sent("DELETE", "/taste/").map((call) => call.route), ["/taste/vendor-quote-follow-up"]);
  await press(ui, button(all(ui.tree, (n) => has(n, "hq-pro-learn") && /Getting ready/.test(text(n)))[0], "Allow Again"), "Allow Again");
  assert.deepEqual(ui.sent("POST", "/calibration/reset").map((call) => call.body), [{ category: "pre_event" }]);
  noJargon(ui.tree, "history");
});

test("History: activity by day, in today's words, with no counts of what it cost", async () => {
  const ui = await mount(overviewOn(), { tab: "history" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^Activity/.test(text(n)))[0];
  const page = text(group);
  assert.doesNotMatch(page, /\btokens?\b/i);
  assert.doesNotMatch(page, /140/);
  assert.doesNotMatch(page, /Checked:|New suggestion:|Changed:/);
  // Days are headings in sentence case.
  assert.deepEqual(byClass(group, "hq-pro-day").map(text), ["Today", "Yesterday"]);
  const lines = byClass(group, "hq-pro-tl-text").map(text);
  assert.equal(lines[0], "Made 1 suggestion.");
  // Three quiet looks in a row are one line, with the span of time.
  assert.equal(lines[1], "3 quiet looks");
  assert.match(text(byClass(group, "hq-pro-tl-row")[1]), /3 quiet looks 10[:.]00\s?(AM)? – 12[:.]00/);
  assert.equal(lines[2], "Compare the two venue quotes");
  // Lines written by older versions are put into today's words.
  assert.equal(lines[3], "Daytime heads-ups every 3 hours.");
  assert.equal(lines[4], "Started a check-in in this bot's chat.");
  assert.equal(lines[6], "Alerted you in this bot's chat: The freeze is tomorrow");
  assert.equal(lines[7], "Forgot what it had learned about follow-ups.");
  assert.equal(lines[8], "'Check the train times for Saturday' was marked done.");
  // Twelve lines, then the rest on request.
  assert.equal(lines.length, 12);
  await press(ui, button(ui.tree, "Show earlier"), "Show earlier");
  assert.equal(byClass(ui.tree, "hq-pro-tl-text").length, 16);
  assert.equal(button(ui.tree, "Show earlier"), undefined);

  // Filters.
  const filter = labelled(ui.tree, "Which activity");
  assert.deepEqual(byRole(filter, "radio").map(text), ["All", "Found", "Messages", "Stopped", "Settings"]);
  await press(ui, byRole(filter, "radio")[3], "Stopped");
  assert.deepEqual(byClass(ui.tree, "hq-pro-tl-text").map(text), ["Kept it from sending a message during the morning check-in. It only reads."]);
  await press(ui, byRole(labelled(ui.tree, "Which activity"), "radio")[4], "Settings");
  assert.deepEqual(byClass(ui.tree, "hq-pro-tl-text").map(text), ["Daytime heads-ups every 3 hours.", "Forgot what it had learned about follow-ups."]);
  noJargon(ui.tree, "history, filtered");
});

test("Settings: a quiet morning says so, and the switch turns that off", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^Check-ins/.test(text(n)))[0];
  assert.match(text(group), /Morning check-in One short message, three things at most, with the work already done\./);
  assert.match(text(group), /Say so on a quiet morning One line when nothing needs you, so you know it looked\./);
  const quiet = labelled(group, "Say so on a quiet morning");
  assert.equal(quiet.props["aria-checked"], true, "on unless you turn it off");
  await press(ui, quiet, "the quiet morning switch");
  assert.deepEqual(settingsSent(ui), [{ morning_all_clear: false }]);

  // No morning check-in, no line about quiet mornings.
  const off = overviewOn();
  off.status.settings.morning_checkin = false;
  off.status.settings.daily_brief_enabled = false;
  const ui2 = await mount(off, { tab: "settings" });
  assert.equal(labelled(ui2.tree, "Say so on a quiet morning"), undefined);
});

test("Settings: the main bot reads your other bots, and says which", async () => {
  // Any other bot: no such row, and the list in Advanced asks plainly.
  const plain = await mount(overviewOn(), { tab: "settings" });
  assert.equal(labelled(plain.tree, "Your other bots"), undefined);

  const data = overviewOn();
  data.is_main_bot = true;
  data.teammates = ["herald", "ivy", "juno", "otto", "wren"];
  const ui = await mount(data, { tab: "settings" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^What it may read/.test(text(n)))[0];
  assert.match(text(group), /Your other bots What they reported that you have not answered, and their tasks waiting on you, so you hear it once, here\. Reading 5: herald, ivy, juno, otto and 1 more\./);
  assert.match(text(ui.tree), /Through connected apps only · all teammates/);
  const row = labelled(group, "Your other bots");
  assert.equal(row.props["aria-checked"], true);
  await press(ui, row, "the other bots switch");
  assert.deepEqual(settingsSent(ui), [{ watch_all_bots: false }]);

  // A main bot with nobody else yet says so.
  const alone = overviewOn();
  alone.is_main_bot = true;
  alone.teammates = [];
  const ui2 = await mount(alone, { tab: "settings" });
  assert.match(text(ui2.tree), /Your other bots .* No other bots found yet\./);
});

test("History: a quiet morning that said so reads as that", async () => {
  const data = overviewOn();
  data.checkins[0] = { ...data.checkins[0], outcome: "all_clear", tool_calls: 2, card_ids: [] };
  const ui = await mount(data, { tab: "history" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^Recent check-ins/.test(text(n)))[0];
  assert.match(text(group), /Morning check-in Today, 8[:.]00\s?(AM)? Nothing needed you · 2 things read/);
});

test("History: recent check-ins, and the next one's view", async () => {
  const ui = await mount(overviewOn(), { tab: "history" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^Recent check-ins/.test(text(n)))[0];
  assert.match(text(group), /Morning check-in Today, 8[:.]00\s?(AM)? Posted · 1 task · 3 things read/);
  assert.match(text(group), /Daytime Heads-Up Yesterday, 2[:.]00\s?(PM)? Nothing to say · 2 things read/);
  await press(ui, all(ui.tree, (n) => n.type === "button" && text(n) === "What the next check-in will see")[0], "the row");
  assert.match(text(dialog(ui.tree)), /Open: Waiting on the shelving quote/);
});

test("History on a wide page: activity, with what it learned beside it", async () => {
  const ui = await mount(overviewOn(), { tab: "history", wide: true });
  const cols = byClass(ui.tree, "hq-pro-cols")[0];
  assert.match(text(byClass(cols, "hq-pro-main")[0]), /^Activity/);
  assert.match(text(all(cols, (n) => n.type === "aside")[0]), /^What it has learned .* Recent check-ins/);
});

test("Forget what it has learned asks first, in the host's own dialog", async () => {
  const ui = await mount(overviewOn(), { tab: "history" });
  await press(ui, button(ui.tree, "Forget what it has learned…"), "the link");
  const ask = dialog(ui.tree);
  assert.ok(has(ask, "hq-confirm"), "the host's confirm dialog is used when it has one");
  assert.match(text(ask), /Forget what it has learned\? Every topic and kind of suggestion goes back to being made as usual\./);
  noJargon(ask, "the forget dialog");
  await press(ui, button(ask, "Cancel"), "Cancel");
  assert.equal(dialog(ui.tree), undefined);
  assert.equal(ui.sent("POST", "/calibration/reset").length, 0);

  await press(ui, button(ui.tree, "Forget what it has learned…"), "the link");
  await press(ui, button(dialog(ui.tree), "Forget"), "Forget");
  assert.deepEqual(ui.sent("POST", "/calibration/reset").map((call) => call.body), [{ category: null }]);
  assert.equal(dialog(ui.tree), undefined);
});

test("a host with no dialog: the page's own sheet does the same job", async () => {
  const ui = await mount(overviewOn(), { tab: "history", hostDialogs: false });
  await press(ui, button(ui.tree, "Forget what it has learned…"), "the link");
  const ask = dialog(ui.tree);
  assert.ok(has(ask, "hq-pro-sheet"));
  assert.equal(ask.props["aria-modal"], "true");
  assert.equal(ask.props["aria-label"], "Forget what it has learned?");
  assert.equal(byClass(ask, "hq-pro-grabber").length, 1);
  assert.ok(labelled(ask, "Close"));
  // A press on the backdrop closes it; a press inside does not.
  const overlay = byClass(ui.tree, "hq-pro-sheet-overlay")[0];
  const backdrop = {};
  overlay.props.onMouseDown({ target: {}, currentTarget: backdrop });
  await ui.settle();
  assert.ok(dialog(ui.tree));
  overlay.props.onMouseDown({ target: backdrop, currentTarget: backdrop });
  await ui.settle();
  assert.equal(dialog(ui.tree), undefined);

  await press(ui, button(ui.tree, "Forget what it has learned…"), "the link");
  await press(ui, button(dialog(ui.tree), "Forget"), "Forget");
  assert.deepEqual(ui.sent("POST", "/calibration/reset").map((call) => call.body), [{ category: null }]);

  // The other sheets open the same way.
  const loops = await mount(overviewOn(), { tab: "loops", hostDialogs: false });
  await press(loops, button(loops.tree, "Watch"), "+ Watch");
  assert.ok(has(dialog(loops.tree), "hq-pro-sheet"));
  assert.match(text(dialog(loops.tree)), /Something to watch/);
});

// ---- Settings -----------------------------------------------------------------------------------

const settingsSent = (ui) => ui.sent("PATCH", "/settings").map((call) => call.body);

test("Settings: a switch saves itself, one key, at once", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  // No Save bar, no native time or number boxes.
  assert.equal(button(ui.tree, "Save"), undefined);
  assert.equal(byClass(ui.tree, "hq-pro-savebar").length, 0);
  assert.equal(all(ui.tree, (n) => n.type === "input" && ["time", "number"].includes(n.props.type)).length, 0);

  const release = ui.hold("PATCH", "/settings");
  await press(ui, labelled(ui.tree, "Midday check-in"), "the Midday switch");
  // Shown at once, before Hermes has answered; only this switch waits.
  const midday = labelled(ui.tree, "Midday check-in");
  assert.equal(midday.props["aria-checked"], true);
  assert.equal(midday.props["aria-busy"], "true");
  assert.equal(labelled(ui.tree, "Morning check-in").props.disabled, false);
  assert.ok(labelled(ui.tree, "Midday check-in time"), "its time appears under it");
  assert.equal(byClass(ui.tree, "hq-pro-saved").length, 0);
  release();
  await ui.settle();
  assert.deepEqual(settingsSent(ui), [{ midday_checkin: true }]);

  // "Saved" shows in that group's heading, then goes.
  const heading = all(ui.tree, (n) => has(n, "hq-pro-group-head") && /^Check-ins/.test(text(n)))[0];
  assert.equal(text(byClass(heading, "hq-pro-saved")[0]), "Saved");
  assert.equal(byClass(ui.tree, "hq-pro-saved").length, 1);
  await ui.tick(1500);
  assert.equal(byClass(ui.tree, "hq-pro-saved").length, 0);
});

test("Settings: a save that fails puts the control back and says so", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  ui.fail("PATCH", "/settings", "Hermes is restarting.");
  await press(ui, labelled(ui.tree, "Connected apps"), "the Connected apps switch");
  assert.deepEqual(settingsSent(ui), [{ scout_tools_enabled: false }]);
  assert.equal(labelled(ui.tree, "Connected apps").props["aria-checked"], true, "back on");
  assert.match(text(snack(ui.tree)), /Hermes is restarting\./);
  assert.ok(has(snack(ui.tree), "is-error"));
  assert.equal(byClass(ui.tree, "hq-pro-saved").length, 0);

  // The same for a pick.
  ui.fail("PATCH", "/settings");
  await press(ui, byRole(labelled(ui.tree, "Daytime Heads-Ups"), "radio")[1], "2h");
  assert.deepEqual(byRole(labelled(ui.tree, "Daytime Heads-Ups"), "radio").map((chip) => chip.props["aria-checked"]), [true, false, false, false]);
});

test("Settings: times, days, looks, presets and where it tells you", async () => {
  const data = overviewOn();
  data.status.settings.checkin_time = "07:45";
  const ui = await mount(data, { tab: "settings" });
  // A time is a list of every half hour; a saved time off that grid stays in it.
  const time = labelled(ui.tree, "Morning check-in time");
  assert.equal(time.type, "select");
  const options = all(time, (n) => n.type === "option").map((n) => n.props.value);
  assert.equal(options.length, 49);
  assert.deepEqual(options.slice(14, 18), ["07:00", "07:30", "07:45", "08:00"]);
  assert.equal(time.props.value, "07:45");
  await type(ui, time, "09:30");
  await press(ui, byRole(labelled(ui.tree, "Active Days"), "radio")[1], "Weekdays");
  await press(ui, byRole(labelled(ui.tree, "Daytime Heads-Ups"), "radio")[2], "3h");
  assert.deepEqual(settingsSent(ui), [{ checkin_time: "09:30" }, { checkin_days: "weekdays" }, { live_radar_hours: 3 }]);
  assert.deepEqual(byRole(labelled(ui.tree, "Daytime Heads-Ups"), "radio").map(text), ["Off", "2h", "3h", "4h"]);
  // One rule of days for every check-in and heads-up, in its own row.
  assert.match(text(all(ui.tree, (n) => has(n, "hq-pro-row") && /^Active Days/.test(text(n)))[0]), /For every check-in and heads-up\./);

  // Morning on, midday off, the night before, heads-ups every 3 hours is "Standard". A preset is one request.
  const presets = byRole(labelled(ui.tree, "How much it checks in"), "radio");
  assert.deepEqual(presets.map((card) => text(byClass(card, "hq-pro-preset-title")[0])), ["Light", "Standard", "Attentive"]);
  assert.deepEqual(presets.map((card) => card.props["aria-checked"]), [false, true, false]);
  await press(ui, presets[2], "Attentive");
  assert.deepEqual(settingsSent(ui)[3], { morning_checkin: true, midday_checkin: true, live_radar_hours: 2, evening_lookahead: true });
  assert.deepEqual(byRole(labelled(ui.tree, "How much it checks in"), "radio").map((card) => card.props["aria-checked"]), [false, false, true]);

  // Where it tells you: three rows, and "Look into it first" belongs to the chat one.
  const places = () => labelled(ui.tree, "Where it tells you");
  assert.deepEqual(byRole(places(), "radio").map((row) => text(byClass(row, "hq-pro-row-title")[0])),
    ["In this bot's chat", "Tasks › Ideas", "Only on the Proactivity page"]);
  assert.ok(labelled(places(), "Look into it first"));
  await press(ui, labelled(places(), "Look into it first"), "Look into it first");
  await press(ui, byRole(places(), "radio")[1], "Tasks › Ideas");
  assert.deepEqual(settingsSent(ui).slice(4), [{ chat_lookup: false }, { finds_go_to: "ideas" }]);
  assert.equal(labelled(places(), "Look into it first"), undefined);

  // Quiet hours: one row, two times.
  await type(ui, labelled(ui.tree, "Quiet hours start"), "23:00");
  await type(ui, labelled(ui.tree, "Quiet hours end"), "07:00");
  assert.deepEqual(settingsSent(ui).slice(6), [{ quiet_start: "23:00" }, { quiet_end: "07:00" }]);
  noJargon(ui.tree, "settings");
});

test("Settings: the day in one line, with a warning when a check-in falls in quiet hours", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  const ribbon = byClass(ui.tree, "hq-pro-ribbon")[0];
  assert.equal(text(byClass(ribbon, "hq-pro-ribbon-hours")[0]), "12a 6a 12p 6p 12a");
  const track = byClass(ribbon, "hq-pro-ribbon-track")[0];
  assert.equal(track.props.role, "img");
  assert.match(track.props["aria-label"], /^Check-ins at 8[:.]00\s?(AM)?, quiet from 10[:.]00\s?(PM)? to 8[:.]00/);
  // Quiet hours wrap midnight: two shaded parts. One dot for the morning check-in, one mark for the
  // night-before heads-up (on unless turned off).
  assert.equal(byClass(track, "hq-pro-ribbon-quiet").length, 2);
  assert.equal(byClass(track, "hq-pro-ribbon-dot").length, 1);
  assert.equal(byClass(track, "hq-pro-ribbon-tick").length, 1);
  assert.match(track.props["aria-label"], /a night-before heads-up at 8[:.]30/);
  assert.equal(byClass(ribbon, "hq-pro-warn").length, 0);

  const data = overviewOn();
  Object.assign(data.status.settings, { checkin_time: "06:30", live_radar_hours: 3 });
  const early = await mount(data, { tab: "settings" });
  const warned = byClass(early.tree, "hq-pro-ribbon")[0];
  assert.ok(has(byClass(byClass(warned, "hq-pro-ribbon-track")[0], "hq-pro-ribbon-dot")[0], "is-warn"));
  assert.match(text(byClass(warned, "hq-pro-warn")[0]), /^The morning check-in still posts at \d{1,2}[:.]\d{2}\s?(AM)?, inside quiet hours\.$/);
  assert.ok(byClass(byClass(warned, "hq-pro-ribbon-track")[0], "hq-pro-ribbon-tick").length >= 3, "the heads-ups are marked");

  // The night-before heads-up is checked against quiet hours too, in the same one sentence.
  const late = overviewOn();
  Object.assign(late.status.settings, { quiet_start: "20:00", evening_time: "21:00" });
  const lateUi = await mount(late, { tab: "settings" });
  const lateRibbon = byClass(lateUi.tree, "hq-pro-ribbon")[0];
  assert.ok(has(byClass(byClass(lateRibbon, "hq-pro-ribbon-track")[0], "hq-pro-ribbon-tick")[0], "is-warn"));
  assert.match(text(byClass(lateRibbon, "hq-pro-warn")[0]), /^The night-before heads-up is skipped while quiet hours are on\.$/);
});

test("Settings: a number is nudged, and saved once the hand has stopped", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  const group = () => labelled(ui.tree, "Extra Nudges a Day");
  const value = () => byRole(group(), "spinbutton")[0];
  // One name for the one limit, and it says check-ins do not count.
  assert.match(text(ui.tree), /Extra Nudges a Day Beyond scheduled check-ins/);
  assert.doesNotMatch(words(ui.tree), /Messages a day|The most it sends you/);
  assert.equal(group().props.role, "group");
  assert.equal(value().props["aria-valuenow"], 3);
  assert.equal(value().props["aria-valuemin"], 0);
  assert.equal(value().props["aria-valuemax"], 10);
  assert.equal(value().props["aria-live"], "polite");
  await press(ui, labelled(ui.tree, "More: Extra Nudges a Day"), "+");
  await press(ui, labelled(ui.tree, "More: Extra Nudges a Day"), "+");
  assert.equal(text(value()), "5", "shown at once");
  assert.equal(settingsSent(ui).length, 0, "not sent while it is still being nudged");
  await ui.tick(449);
  assert.equal(settingsSent(ui).length, 0);
  await ui.tick(1);
  assert.deepEqual(settingsSent(ui), [{ daily_message_budget: 5 }]);

  // Nudged away and back again: nothing to save.
  await press(ui, labelled(ui.tree, "Fewer: Extra Nudges a Day"), "−");
  await press(ui, labelled(ui.tree, "More: Extra Nudges a Day"), "+");
  await ui.tick(450);
  assert.equal(settingsSent(ui).length, 1);

  // It stops at its ends, and nought reads as a word.
  for (let i = 0; i < 5; i += 1) await press(ui, labelled(ui.tree, "Fewer: Extra Nudges a Day"), "−");
  assert.equal(text(value()), "None");
  assert.equal(value().props["aria-valuetext"], "None");
  assert.equal(labelled(ui.tree, "Fewer: Extra Nudges a Day").props.disabled, true);
  await ui.tick(450);
  assert.deepEqual(settingsSent(ui)[1], { daily_message_budget: 0 });

  // The arrow keys work on the number itself.
  value().props.onKeyDown(Object.assign(event(), { key: "ArrowUp" }));
  await ui.settle();
  await ui.tick(450);
  assert.deepEqual(settingsSent(ui)[2], { daily_message_budget: 1 });

  // A failed save puts the number back.
  ui.fail("PATCH", "/settings");
  await press(ui, labelled(ui.tree, "More: Extra Nudges a Day"), "+");
  await ui.tick(450);
  assert.equal(text(value()), "1");
});

test("Settings: a number still on its way is sent when the page goes away", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  await press(ui, labelled(ui.tree, "More: Extra Nudges a Day"), "+");
  assert.equal(settingsSent(ui).length, 0);
  ui.unmount();
  await ui.settle();
  assert.deepEqual(settingsSent(ui), [{ daily_message_budget: 4 }]);
});

test("Settings: your own words save when you pause or leave the box", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  const box = () => labelled(ui.tree, "Watch for");
  assert.equal(box().type, "textarea");
  await type(ui, box(), "Replies  I owe ");
  await ui.tick(1199);
  assert.equal(settingsSent(ui).length, 0);
  await type(ui, box(), "Replies  I owe people ");
  await ui.tick(1199);
  assert.equal(settingsSent(ui).length, 0, "typing again starts the wait again");
  await ui.tick(1);
  assert.deepEqual(settingsSent(ui), [{ focus_note: "Replies  I owe people " }]);

  // Leaving the box tidies the spaces and saves at once.
  box().props.onBlur();
  await ui.settle();
  assert.equal(box().props.value, "Replies I owe people");
  assert.deepEqual(settingsSent(ui)[1], { focus_note: "Replies I owe people" });
  // Leaving it again with nothing new sends nothing.
  box().props.onBlur();
  await ui.settle();
  assert.equal(settingsSent(ui).length, 2);

  // Starters: one tap adds a phrase, and the ones already there are not shown again.
  const starters = () => byClass(all(ui.tree, (n) => has(n, "hq-pro-field") && /^Watch for/.test(text(n)))[0], "hq-pro-starter").map(text);
  assert.deepEqual(starters(), ["Anything with a date this week", "Invoices and renewals"]);
  await press(ui, button(ui.tree, "Invoices and renewals"), "a starter");
  assert.deepEqual(settingsSent(ui)[2], { focus_note: "Replies I owe people, invoices and renewals" });
  assert.deepEqual(starters(), ["Anything with a date this week"]);

  const leave = labelled(ui.tree, "Leave alone");
  assert.equal(leave.props.maxLength, 600);
  await press(ui, button(ui.tree, "Family plans"), "a starter");
  assert.deepEqual(settingsSent(ui)[3], { skip_note: "Family plans" });
});

test("Settings: what it may read, and the promise under it", async () => {
  const ui = await mount(overviewOn(), { tab: "settings" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^What it may read/.test(text(n)))[0];
  assert.match(text(group), /Your chats with this bot Only your own one-to-one chats\./);
  assert.match(text(group), /Connected apps/);
  assert.match(text(byClass(group, "hq-pro-guarantee")[0]), /Read-only, always Whatever you choose, it only reads and tells you\./);
  await press(ui, labelled(group, "Your chats with this bot"), "the switch");
  assert.deepEqual(settingsSent(ui), [{ scan_recent_chats: false }]);
});

test("GBrain waits for the CLI but a previously granted source can always be turned off", async () => {
  const data = overviewOn();
  const label = "GBrain Knowledge Base";
  data.status.gbrain_available = false;
  const missing = await mount(data, { tab: "settings" });
  assert.equal(labelled(missing.tree, label).props.disabled, true);
  assert.match(text(missing.tree), /Open GBrain in HQ/);
  data.status.settings.gbrain_enabled = true;
  const removed = await mount(data, { tab: "settings" });
  await press(removed, labelled(removed.tree, label), label);
  assert.deepEqual(settingsSent(removed), [{ gbrain_enabled: false }]);
  data.status.gbrain_available = true;
  data.status.settings.gbrain_enabled = false;
  const available = await mount(data, { tab: "settings" });
  await press(available, labelled(available.tree, label), label);
  assert.deepEqual(settingsSent(available), [{ gbrain_enabled: true }]);
});

test("Settings: Advanced is five groups, one open at a time, each in plain words", async () => {
  const data = overviewOn();
  data.status.settings.daily_offer_budget = 4;
  const ui = await mount(data, { tab: "settings" });
  const advanced = () => all(ui.tree, (n) => has(n, "hq-pro-group") && /^Advanced/.test(text(n)))[0];
  const folds = () => byClass(advanced(), "hq-pro-disclose");
  assert.deepEqual(folds().map((fold) => text(byClass(fold, "hq-pro-row-title")[0])),
    ["How it speaks up", "What it keeps track of", "Background looks", "Daily limits", "Tools and teammates"]);
  // Each says what it is set to, and a dot marks the one that is not as it came.
  assert.deepEqual(folds().map((fold) => text(byClass(fold, "hq-pro-row-sub")[0])), [
    "In the order things come",
    "Keeping track · 6 of 6 kinds suggested",
    "Every hour · nudges after 3 quiet days",
    "4 suggestions · 2 time-sensitive",
    "Through connected apps only · no teammates",
  ]);
  assert.deepEqual(folds().map((fold) => byClass(fold, "hq-pro-changed").length), [0, 0, 0, 1, 0]);
  assert.equal(folds().every((fold) => fold.props["aria-expanded"] === false), true);
  assert.equal(folds().every((fold) => byClass(fold, "hq-pro-tile").length === 1), true);

  const openFold = async (idx) => {
    await press(ui, folds()[idx], "the fold");
    assert.deepEqual(folds().map((fold) => fold.props["aria-expanded"]), [0, 1, 2, 3, 4].map((i) => i === idx));
    noJargon(advanced(), "advanced " + idx);
    return byClass(advanced(), "is-settings")[0];
  };

  let body = await openFold(0);
  assert.match(text(body), /Put Overdue Items First What is overdue jumps the line\./);
  await press(ui, labelled(body, "Put Overdue Items First"), "Put Overdue Items First");
  assert.equal(text(byClass(folds()[0], "hq-pro-row-sub")[0]), "Overdue items first");
  await press(ui, labelled(advanced(), "Go one step further in chats"), "the switch");

  body = await openFold(1);
  assert.match(text(body), /Keep track of what is left open .* Notice requests you repeat .* Kinds of suggestion to make/);
  await press(ui, labelled(body, "Things gone quiet"), "a kind's switch");
  assert.equal(labelled(advanced(), "Things gone quiet").props["aria-checked"], false);
  await press(ui, labelled(advanced(), "Requests you repeat"), "a kind's switch");

  body = await openFold(2);
  assert.ok(labelled(body, "Look every hour"));
  assert.ok(labelled(body, "Let a small model read new messages"));
  // Days on the page, hours on the wire.
  const days = byRole(labelled(body, "Days of chats to read the first time"), "spinbutton")[0];
  assert.equal(days.props["aria-valuenow"], 3);
  assert.equal(days.props["aria-valuemax"], 14);
  await press(ui, labelled(body, "More: Days of chats to read the first time"), "+");
  await ui.tick(450);

  body = await openFold(3);
  assert.deepEqual(byRole(body, "spinbutton").map((n) => n.props["aria-label"]),
    ["Suggestions a day", "Time-sensitive ones a day", "Open items mentioned per message"]);

  body = await openFold(4);
  await press(ui, labelled(body, "Read Mail and Calendar Directly"), "the switch");
  const tools = labelled(advanced(), "Command-line tools it may read with");
  assert.deepEqual(all(tools, (n) => n.type === "button").map((n) => [text(n), n.props["aria-pressed"]]),
    [["GitHub", true], ["Google Workspace", true], ["Spark Mail", true]]);
  await press(ui, all(tools, (n) => n.type === "button")[2], "Spark Mail");
  await type(ui, labelled(advanced(), "A teammate bot's name"), "Otto, wren");
  await press(ui, button(advanced(), "Add"), "Add");
  assert.match(text(advanced()), /Reads mail and calendar directly · 2 teammates/);
  await press(ui, labelled(advanced(), "Remove otto"), "the ✕ on a name");

  assert.deepEqual(settingsSent(ui), [
    { autonomy_mode: "full" },
    { in_turn_enabled: false },
    { disabled_categories: ["stale_check"] },
    { disabled_categories: ["stale_check", "pattern_automation"] },
    { scan_lookback_hours: 96 },
    { cli_read_enabled: true },
    { cli_read_programs: ["gh", "gws"] },
    { watch_bots: ["otto", "wren"] },
    { watch_bots: ["wren"] },
  ]);
  assert.equal(text(byClass(ui.tree, "is-center").slice(-1)[0]), "For this bot only · Proactivity (Beta) " + version);
  assert.equal(version, "0.8.0-beta.4");
  assert.equal(manifest.label, "Proactivity", "the page is called Proactivity; the app's settings page keeps (Beta)");
});

test("Settings & Watches 0.7.0: night-before look, auto horizon watches, and budget activity in plain words", async () => {
  const data = overviewOn();
  data.watches.push(
    {
      id: "wt_flt",
      kind: "flight",
      label: "Flight UA 412 AUS to DEN",
      target: "AUS->DEN",
      condition: { event_at: "2026-03-05T12:45:00Z", auto: true },
    },
    {
      id: "wt_ship",
      kind: "shipment",
      label: "UPS package arriving tomorrow",
      target: "UPS",
      condition: { event_at: "2026-03-05T18:00:00Z", auto: true },
    }
  );
  data.checkins.unshift({
    id: "ck_ev",
    slot: "evening",
    local_date: "2026-03-04",
    trigger: "cron",
    started_at: "2026-03-04T02:30:00Z",
    finished_at: "2026-03-04T02:30:12Z",
    outcome: "alerted",
    tool_calls: 3,
    blocked_calls: 0,
    card_ids: ["of_9"],
  });
  data.audit.unshift({
    id: 31,
    event_type: "fence_budget_reached",
    summary: "Reached the read limit during a daytime look.",
    tokens_used: 0,
    at: "2026-03-04T19:30:00Z",
    outcome: "budget_reached",
  });

  // Settings: Night-Before Heads-Up switch & time picker save cleanly with zero jargon.
  const uiSet = await mount(data, { tab: "settings" });
  const evSwitch = labelled(uiSet.tree, "Night-Before Heads-Up");
  assert.ok(evSwitch, "Night-Before Heads-Up switch exists");
  assert.equal(evSwitch.props["aria-checked"], true);
  const evTime = labelled(uiSet.tree, "Night-Before Heads-Up time");
  assert.ok(evTime, "Night-Before Heads-Up time picker exists");
  await type(uiSet, evTime, "21:00");
  await press(uiSet, evSwitch, "Night-Before Heads-Up switch");
  assert.deepEqual(settingsSent(uiSet), [{ evening_time: "21:00" }, { evening_lookahead: false }]);
  noJargon(uiSet.tree, "settings 0.7.0");

  // Open Items: auto-watched flight & shipment render cleanly in Things to watch.
  const uiLoops = await mount(data, { tab: "loops" });
  const pageLoops = text(uiLoops.tree);
  assert.match(pageLoops, /Flight UA 412 AUS to DEN/);
  assert.match(pageLoops, /watched automatically/);
  assert.match(pageLoops, /UPS package arriving tomorrow/);
  noJargon(uiLoops.tree, "loops 0.7.0");

  // History: Night-Before Heads-Up slot and budget-limit activity render cleanly.
  const uiHist = await mount(data, { tab: "history" });
  const pageHist = text(uiHist.tree);
  assert.match(pageHist, /Night-Before Heads-Up/);
  assert.match(pageHist, /Reached the read limit during a daytime heads-up\./);
  noJargon(uiHist.tree, "history 0.7.0");
});

// ---- 0.8.0: one name per thing, pause, Undo on Hide, and the page inside Hermes HQ ----------------

/** What a 0.8 Hermes adds to its status. Older keys stay, so the page reads either. */
function overview080() {
  const data = overviewOn();
  const st = data.status;
  st.version = "0.8.0-beta.1";
  st.budgets = Object.assign({}, st.budgets, {
    messages_used_24h: 1, messages_limit_24h: 1, messages_used_today: 1, messages_limit_today: 1,
    messages_reset_at: "2026-03-05T00:00:00-06:00",
  });
  st.paused_until = null;
  st.settings.paused_until = "";
  st.nudges_paused_until = null;
  st.missed_checkin = null;
  st.schedule_trouble = null;
  st.evening_job = "on";
  st.radar_job = "off";
  st.inbox = Object.assign({}, st.inbox, { where: "chat" });
  return data;
}

test("0.8: today's nudges come from the new keys, and the old ones still work", async () => {
  const data = overview080();
  data.status.budgets.messages_used_24h = 0;
  const ui = await mount(data, { wide: true });
  const aside = all(ui.tree, (n) => n.type === "aside")[0];
  assert.match(text(aside), /Nudges Today Today's extra nudges are used\. Check-ins still come\. 1 of 1/);

  // An older Hermes with only the rolling 24 hours.
  const old = overviewOn();
  const oldUi = await mount(old, { wide: true });
  assert.match(text(all(oldUi.tree, (n) => n.type === "aside")[0]), /Nudges Today Beyond scheduled check-ins\. 1 of 3/);
  // Finds that do not go to the chat count suggestions instead.
  const ideas = overview080();
  Object.assign(ideas.status.inbox, { to_chat: false, where: "ideas" });
  ideas.status.settings.finds_go_to = "ideas";
  const ideasUi = await mount(ideas, { wide: true });
  assert.match(text(all(ideasUi.tree, (n) => n.type === "aside")[0]), /Suggestions Today 0 of 6/);
});

test("0.8: when today's extra nudges are used, daytime heads-ups read Paused until tomorrow", async () => {
  const data = overview080();
  data.status.settings.live_radar_hours = 3;
  data.status.nudges_paused_until = "2026-03-05T00:00:00-06:00";
  const ui = await mount(data, { wide: true });
  assert.match(text(all(ui.tree, (n) => n.type === "aside")[0]), /Daytime Heads-Ups Today's extra nudges are used\. Paused until tomorrow/);
  const settings = await mount(data, { tab: "settings" });
  const row = all(settings.tree, (n) => has(n, "hq-pro-row") && /^Daytime Heads-Ups/.test(text(n)))[0];
  assert.match(text(row), /Paused until tomorrow\. Today's extra nudges are used\./);

  // Once midnight has passed on the Hermes clock, they read as usual again.
  data.status.nudges_paused_until = "2026-03-04T00:00:00-06:00";
  const later = await mount(data, { wide: true });
  assert.match(text(all(later.tree, (n) => n.type === "aside")[0]), /Daytime Heads-Ups Quiet unless something is urgent\. Every 3 hours/);
});

test("0.8: Pause Until Tomorrow, shown at the top with Resume", async () => {
  const ui = await mount(overview080(), { tab: "settings" });
  const speak = () => all(ui.tree, (n) => has(n, "hq-pro-row") && /^Speak Up/.test(text(n)))[0];
  assert.match(text(speak()), /Posts check-ins and heads-ups where you pick below\./);
  await press(ui, button(speak(), "Pause Until Tomorrow"), "Pause Until Tomorrow");
  assert.deepEqual(settingsSent(ui), [{ paused_until: "tomorrow" }]);
  const line = byClass(ui.tree, "hq-pro-status")[0];
  assert.equal(text(line), "Paused until tomorrow Resume");
  assert.match(text(speak()), /Paused until tomorrow\. It keeps track meanwhile\./);
  await press(ui, button(line, "Resume"), "Resume");
  assert.deepEqual(settingsSent(ui)[1], { paused_until: "" });
  assert.match(text(byClass(ui.tree, "hq-pro-status")[0]), /^On · Next check-in tomorrow/);
  assert.ok(button(speak(), "Pause Until Tomorrow"));

  // A pause Hermes reports (set from the app, say) shows the same way; one that has run out does not.
  const paused = overview080();
  paused.status.paused_until = paused.status.settings.paused_until = "2026-03-05T00:00:00-06:00";
  assert.equal(text(byClass((await mount(paused)).tree, "hq-pro-status")[0]), "Paused until tomorrow Resume");
  const older = overviewOn();
  older.status.paused_until = "2026-03-05T00:00:00-06:00";
  assert.equal(text(byClass((await mount(older)).tree, "hq-pro-status")[0]), "Paused until tomorrow Resume");
  paused.status.paused_until = paused.status.settings.paused_until = "2026-03-04T12:00:00-06:00";
  assert.match(text(byClass((await mount(paused)).tree, "hq-pro-status")[0]), /^On · Next check-in/);
});

test("0.8: Speak Up is one switch; off keeps track quietly, on puts back how it spoke", async () => {
  const data = overview080();
  data.status.settings.autonomy_mode = "full";
  const ui = await mount(data, { tab: "settings" });
  const speak = () => labelled(ui.tree, "Speak Up");
  assert.equal(speak().props["aria-checked"], true);
  await press(ui, speak(), "Speak Up");
  assert.deepEqual(settingsSent(ui), [{ autonomy_mode: "observe" }]);
  const row = all(ui.tree, (n) => has(n, "hq-pro-row") && /^Speak Up/.test(text(n)))[0];
  assert.match(text(row), /Keeping track quietly\. Nothing is posted until you turn Speak Up back on\./);
  assert.equal(button(row, "Pause Until Tomorrow"), undefined, "nothing to pause while it is quiet");
  assert.equal(text(byClass(ui.tree, "hq-pro-status")[0]), "On · Keeping track quietly");
  await press(ui, speak(), "Speak Up");
  assert.deepEqual(settingsSent(ui)[1], { autonomy_mode: "full" }, "overdue items first, as before");

  // Put Overdue Items First waits for Speak Up.
  const quiet = overview080();
  quiet.status.settings.autonomy_mode = "observe";
  const quietUi = await mount(quiet, { tab: "settings" });
  await press(quietUi, all(quietUi.tree, (n) => n.type === "button" && /^How it speaks up/.test(text(n)))[0], "the fold");
  assert.equal(labelled(quietUi.tree, "Put Overdue Items First").props.disabled, true);
  assert.match(text(quietUi.tree), /Put Overdue Items First Turn Speak Up on first\./);
  await press(quietUi, labelled(quietUi.tree, "Speak Up"), "Speak Up");
  assert.deepEqual(settingsSent(quietUi), [{ autonomy_mode: "prep" }]);
});

test("0.8: Hide says Hidden · Fewer like this, and Undo takes it back", async () => {
  const ui = await mount(overview080());
  await press(ui, button(byClass(ui.tree, "hq-pro-task")[0], "Hide"), "Hide");
  assert.equal(text(snack(ui.tree)), "Hidden · Fewer like this Undo");
  assert.equal(byClass(ui.tree, "hq-pro-task").length, 0);
  await press(ui, button(snack(ui.tree), "Undo"), "Undo");
  assert.deepEqual(ui.sent("POST", "/tasks/").map((call) => call.route), ["/tasks/pt-1111111111/hide", "/tasks/pt-1111111111/unhide"]);
  assert.equal(byClass(ui.tree, "hq-pro-task").length, 1, "the card is back");
  assert.match(text(snack(ui.tree)), /Back on the list/);

  // The Undo bar goes after five seconds.
  await press(ui, button(byClass(ui.tree, "hq-pro-task")[0], "Hide"), "Hide");
  await ui.tick(5000);
  assert.equal(snack(ui.tree), undefined);
});

test("0.8: a Hermes without Undo for Hide answers 404 once; after that no Undo is offered", async () => {
  const data = overview080();
  data.deck_tasks.push({ card_id: "pt-2222222222", title: "Compare the two venue quotes", pitch: "Both are in.",
    source: "Mail · Mon", icon: "compare", status: "pending", created_at: "2026-03-04T14:00:16Z" });
  const ui = await mount(data);
  ui.fail("POST", "/tasks/pt-1111111111/unhide", "Not Found", false, 404);
  await press(ui, button(byClass(ui.tree, "hq-pro-task")[0], "Hide"), "Hide");
  await press(ui, button(snack(ui.tree), "Undo"), "Undo");
  assert.match(text(snack(ui.tree)), /This Hermes can't undo a hide\. Allow the topic again in History\./);
  await press(ui, button(byClass(ui.tree, "hq-pro-task")[0], "Hide"), "Hide");
  assert.equal(text(snack(ui.tree)), "Hidden · Fewer like this");
  assert.equal(button(snack(ui.tree), "Undo"), undefined);
});

test("0.8: a card Hermes expired is settled: no Hide, not counted", async () => {
  const data = overview080();
  data.deck_tasks[0].status = "expired";
  const ui = await mount(data);
  assert.equal(byClass(ui.tree, "hq-pro-task").length, 0);
  assert.equal(text(byRole(ui.tree, "tab")[0]), "Today 2");
});

test("0.8: a check-in that did not run says so on Today", async () => {
  const data = overview080();
  data.status.missed_checkin = { slot: "morning", date: "2026-03-04", reason: "host_offline" };
  const ui = await mount(data);
  const page = text(byRole(ui.tree, "tabpanel")[0]);
  assert.match(page, /This morning's check-in didn't run Hermes was offline at the time\. Check In Now posts one whenever you like\./);
  assert.ok(page.indexOf("didn't run") < page.indexOf("Waiting for you"), "it comes first");
  data.status.missed_checkin = { slot: "morning", date: "2026-03-03", reason: "schedule_refused" };
  assert.match(text((await mount(data, { wide: true })).tree), /Yesterday's morning check-in didn't run Hermes refused its timer\./);
  data.status.missed_checkin = { slot: "evening", date: "2026-03-04", reason: "host_offline" };
  assert.match(text((await mount(data)).tree), /Today's night-before heads-up didn't run Hermes was offline at the time\./);
  data.status.missed_checkin = null;
  assert.doesNotMatch(text((await mount(data)).tree), /didn't run/);
});

test("0.8: schedule trouble names the timer; a Hermes with no timers gets no Try Again", async () => {
  const refused = overview080();
  refused.status.schedule_trouble = { job: "evening", kind: "refused", message: "Hermes said the job list is full." };
  const ui = await mount(refused);
  assert.equal(text(byClass(ui.tree, "hq-pro-status")[0]), "Hermes refused the night-before timer Details");
  await press(ui, button(ui.tree, "Details"), "Details");
  const sheet = dialog(ui.tree);
  assert.match(text(sheet), /Hermes said the job list is full\./);
  await press(ui, button(sheet, "Try Again"), "Try Again");
  assert.deepEqual(settingsSent(ui), [{ evening_lookahead: true }]);

  const none = overview080();
  none.status.schedule_trouble = { job: "morning", kind: "unsupported", message: "" };
  const noneUi = await mount(none);
  assert.equal(text(byClass(noneUi.tree, "hq-pro-status")[0]), "This Hermes can't run scheduled jobs Details");
  await press(noneUi, button(noneUi.tree, "Details"), "Details");
  assert.equal(button(dialog(noneUi.tree), "Try Again"), undefined);

  // An older Hermes: the night-before job's own state counts too.
  const old = overviewOn();
  old.status.evening_job = "degraded";
  assert.equal(text(byClass((await mount(old)).tree, "hq-pro-status")[0]), "Hermes refused the night-before timer Details");
});

test("0.8: Where it tells you shows Hermes's note when finds really go somewhere else", async () => {
  const data = overview080();
  Object.assign(data.status.inbox, { where: "page", to_chat: false, note: "There is no chat to post in yet, so finds stay on this page." });
  const ui = await mount(data, { tab: "settings" });
  const group = all(ui.tree, (n) => has(n, "hq-pro-group") && /^Where it tells you/.test(text(n)))[0];
  assert.match(text(group), /There is no chat to post in yet, so finds stay on this page\./);
  const same = await mount(overview080(), { tab: "settings" });
  const plain = all(same.tree, (n) => has(n, "hq-pro-group") && /^Where it tells you/.test(text(n)))[0];
  assert.doesNotMatch(text(plain), /The bot looks into what it finds/);
});

test("0.8: turning on says when the first check-in comes, offers one now, and shows the first scan", async () => {
  const data = overviewOff();
  data.firstScan = true;
  const ui = await mount(data, {
    prepare(hermes) {
      // What a 0.8 Hermes reports once it is on.
      const before = hermes.data.status;
      Object.defineProperty(before, "next_checkin", {
        configurable: true, enumerable: true,
        get() { return before.enabled ? { at: "2026-03-05T08:00:00-06:00", slot: "morning", weekdays_only: false } : null; },
      });
    },
  });
  await press(ui, button(ui.tree, "Turn On Proactivity"), "Turn On");
  assert.match(text(snack(ui.tree)), /^First check-in tomorrow at 8[:.]00\s?(AM)?\. Check In Now$/);
  assert.match(text(byClass(ui.tree, "hq-pro-status")[0]), /Scanning recent chats…/);
  await press(ui, button(snack(ui.tree), "Check In Now"), "Check In Now in the bar");
  assert.equal(ui.sent("POST", "/checkin").length, 1);
  assert.match(text(snack(ui.tree)), /Check-in started/);
});

test("0.8: the turn-on screen says what it is and what it reads", async () => {
  const ui = await mount(overviewOff());
  const page = text(ui.tree);
  assert.match(page, /Proactivity lets your bot keep an eye on what you’ve left open \(replies you owe, deadlines, trips\) and tell you in its chat\. It only reads; it never sends, books or changes anything for you\./);
  assert.match(page, /It reads this bot’s 1:1 chats, its connected apps \(calendar, mail, Slack, Notion\) and, on your main bot, your chats with your other bots and their unanswered reports — read-only\./);
  assert.match(page, /What it reads goes only to the model your bot already uses\./);
});

test("inside Hermes HQ: records only, no Settings tab, no switch, one line to the app's settings", async () => {
  const ui = await mount(overview080(), { hq: true, storedTab: "settings" });
  assert.deepEqual(byRole(ui.tree, "tab").map(text), ["Today 3", "Open Items 3", "History"]);
  assert.equal(byRole(ui.tree, "tabpanel")[0].props.id, "hq-pro-panel-today", "a remembered Settings tab falls back to Today");
  assert.equal(labelled(ui.tree, "Proactivity"), undefined, "no on/off switch");
  assert.equal(labelled(ui.tree, "Speak Up"), undefined);
  const lines = byClass(ui.tree, "hq-pro-foot").map(text);
  assert.equal(lines.filter((line) => line === "Change settings in Settings › Proactivity (Beta).").length, 1);
  // The keyboard wraps over the three tabs.
  byRole(ui.tree, "tab")[0].props.onKeyDown(Object.assign(event(), { key: "ArrowLeft" }));
  await ui.settle();
  assert.equal(byRole(ui.tree, "tab")[2].props["aria-selected"], true);
  assert.match(text(ui.tree), /Change settings in Settings › Proactivity \(Beta\)\./);
  // An address asking for Settings opens Today instead.
  const fromHash = await mount(overview080(), { hq: true, tab: "settings" });
  assert.equal(byRole(fromHash.tree, "tabpanel")[0].props.id, "hq-pro-panel-today");
  // The schedule sheet does not send you to a tab that is not there.
  await press(ui, byRole(ui.tree, "tab")[0], "Today");
  await press(ui, labelled(ui.tree, "Schedule details"), "the first card");
  assert.equal(button(dialog(ui.tree), "Change in Settings"), undefined);
  assert.match(text(dialog(ui.tree)), /Change settings in Settings › Proactivity \(Beta\)\./);
  // Records still work: Check In Now, Hide and Undo, Open Items.
  await press(ui, button(dialog(ui.tree), "Done"), "Done");
  await press(ui, button(ui.tree, "Check In Now"), "Check In Now");
  assert.equal(ui.sent("POST", "/checkin").length, 1);
  noJargon(ui.tree, "inside HQ");

  // A paused bot still offers Resume, since the pause is about what you see here.
  const paused = overview080();
  paused.status.paused_until = paused.status.settings.paused_until = "2026-03-05T00:00:00-06:00";
  const pausedUi = await mount(paused, { hq: true });
  assert.equal(text(byClass(pausedUi.tree, "hq-pro-status")[0]), "Paused until tomorrow Resume");
});

test("inside Hermes HQ and off: no turn-on screen, just where to turn it on", async () => {
  const ui = await mount(overviewOff(), { hq: true });
  const page = text(ui.tree);
  assert.match(page, /Proactivity Beta Off · Nothing is read, noted or sent/);
  assert.doesNotMatch(page, /Keep track without the noise|Turn On Proactivity|Before you start/);
  assert.match(page, /Proactivity is off for this bot\. Change settings in Settings › Proactivity \(Beta\)\./);
  assert.equal(labelled(ui.tree, "Proactivity"), undefined);
  assert.equal(page.split("Change settings in Settings").length - 1, 1);

  // Off with things from before: the three record tabs stay, each with the one line.
  const data = overview080();
  data.status.enabled = false;
  data.status.settings.enabled = false;
  const past = await mount(data, { hq: true });
  assert.deepEqual(byRole(past.tree, "tab").map(text), ["Today", "Open Items 3", "History"]);
  assert.equal(text(past.tree).split("Change settings in Settings").length - 1, 1);
  await press(past, byRole(past.tree, "tab")[2], "History");
  assert.equal(text(past.tree).split("Change settings in Settings").length - 1, 1);
  assert.match(text(past.tree), /What it has learned/);

  // In a plain browser, the same bot keeps its switch, its Settings tab and its turn-on screen.
  const browser = await mount(overviewOff());
  assert.ok(labelled(browser.tree, "Proactivity"));
  assert.ok(button(browser.tree, "Turn On Proactivity"));
  assert.doesNotMatch(text(browser.tree), /Change settings in Settings ›/);
});

// ---- Every surface, in plain words --------------------------------------------------------------

test("no word only its author understood, on any tab, sheet or width", async () => {
  for (const wide of [false, true]) {
    for (const tab of ["today", "loops", "history", "settings"]) {
      const ui = await mount(overviewOn(), { tab, wide });
      noJargon(ui.tree, `${tab}${wide ? ", wide" : ""}`);
      // Every fold on the tab, opened.
      for (let i = 0; i < 12; i += 1) {
        const shut = all(ui.tree, (n) => n.type === "button" && n.props["aria-expanded"] === false);
        if (!shut[i]) break;
        await press(ui, shut[i], "a fold");
        noJargon(ui.tree, `${tab}, fold ${i}`);
      }
      // Nothing in capitals that is not written that way: headings are sentence case.
      for (const title of byClass(ui.tree, "hq-pro-group-title")) assert.doesNotMatch(text(title), /^[A-Z ]{4,}$/);
    }
  }
  const quiet = overviewOn();
  quiet.status.settings.autonomy_mode = "observe";
  quiet.status.next_checkin = null;
  const observe = await mount(quiet);
  assert.equal(text(byClass(observe.tree, "hq-pro-status")[0]), "On · Keeping track quietly");
  noJargon(observe.tree, "keeping track only");
  noJargon((await mount(overviewOff(), { wide: true })).tree, "off, wide");
  assert.doesNotMatch(manifest.description, /Chief[- ]of[- ]Staff/i);
});

// ---- Loading, and when it cannot load ------------------------------------------------------------

test("the first load: placeholders, then an error page with Try Again", async () => {
  let release;
  const ui = await mount(overviewOn(), {
    prepare(hermes) {
      release = hermes.hold("GET", "/overview");
      hermes.fail("GET", "/overview", "connect ECONNREFUSED 127.0.0.1:9119");
    },
  });
  // Still waiting: the page is marked busy and shows no words yet.
  assert.equal(byClass(ui.tree, "hq-pro-loading")[0].props["aria-busy"], "true");
  assert.ok(byClass(ui.tree, "hq-pro-skel").length > 6);
  assert.equal(byRole(ui.tree, "tablist").length, 0);
  assert.equal(text(ui.tree), "");
  release();
  await ui.settle();
  const problem = byClass(ui.tree, "hq-pro-problem")[0];
  assert.equal(problem.props.role, "alert");
  assert.match(text(problem), /Proactivity didn't load This page couldn't reach Hermes\. Check that Hermes is running, then try again\./);
  assert.equal(text(byClass(problem, "hq-pro-problem-detail")[0]), "connect ECONNREFUSED 127.0.0.1:9119");
  noJargon(problem, "the error page");
  await press(ui, button(problem, "Try Again"), "Try Again");
  assert.equal(byClass(ui.tree, "hq-pro-problem").length, 0);
  assert.equal(byRole(ui.tree, "tab").length, 4);
});

test("a refresh behind the scenes that fails leaves the page as it is", async () => {
  const ui = await mount(overviewOn());
  ui.fail("GET", "/overview", "connect ECONNREFUSED 127.0.0.1:9119", true);
  await press(ui, button(ui.tree, "Check In Now"), "Check In Now");
  assert.equal(ui.sent("POST", "/checkin").length, 1);
  assert.ok(ui.sent("GET", "/overview").length >= 2, "it did ask again");
  assert.equal(byClass(ui.tree, "hq-pro-problem").length, 0);
  assert.ok(byRole(ui.tree, "tablist")[0]);
  assert.match(text(ui.tree), /Waiting for you/);
});

// ---- The stylesheet and the script, read as text -------------------------------------------------

test("the stylesheet keeps its promises: host colours, a floor under every size, nothing wider than the page", () => {
  const css = fs.readFileSync(stylePath, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
  // Every size of type is a token, and every token is max(Npx, the host's smallest).
  const sizes = [...css.matchAll(/font-size:\s*([^;]+);/g)].map((m) => m[1].trim());
  assert.ok(sizes.length > 60);
  for (const size of sizes) assert.match(size, /^var\(--p-s\d\d\)$/, size);
  const tokens = [...css.matchAll(/--p-s(\d\d):\s*([^;]+);/g)];
  assert.ok(tokens.length >= 8);
  for (const token of tokens) assert.equal(token[2].trim(), `max(${token[1]}px, var(--p-min))`);
  // Boxes you type in are 16px, so iOS does not zoom the page.
  for (const rule of [/\.hq-pro-input,\s*\.hq-pro-textarea\s*{[^}]*font-size:\s*var\(--p-s16\)/, /\.hq-pro-pick select\s*{[^}]*font-size:\s*var\(--p-s16\)/]) {
    assert.match(css, rule);
  }
  // Colours come from the host first.
  for (const token of ["--p-bg", "--p-on-tint", "--p-glass", "--p-glass-edge", "--p-tint-soft", "--p-green-soft", "--p-orange-soft",
    "--p-red-soft", "--p-ink-soft", "--p-r-chip", "--p-r-well"]) assert.match(css, new RegExp(token + ":"), token);
  assert.match(css, /--p-card:\s*var\(--hq-card, var\(--card,/);
  assert.match(css, /--p-tint-soft:\s*color-mix\(/);
  assert.match(css, /light-dark\(/);
  // The page is a container, as wide as it is given.
  assert.match(css, /\.hq-pro-page\s*{[^}]*width:\s*100%;[^}]*max-width:\s*none;[^}]*container-type:\s*inline-size;[^}]*container-name:\s*pro;/);
  assert.match(css, /@container pro \(min-width: 600px\)/);
  assert.match(css, /@container pro \(min-width: 860px\)/);
  assert.match(css, /grid-template-columns:\s*minmax\(0, 1fr\) 320px;\s*gap:\s*24px;\s*align-items:\s*start;/);
  assert.match(css, /\.hq-pro-aside\s*{[^}]*position:\s*sticky;\s*top:\s*16px;/);
  // Nothing that can push the page sideways, and nothing shouted.
  assert.doesNotMatch(css, /100vw/);
  assert.doesNotMatch(css, /text-transform:\s*uppercase/);
  for (const track of [...css.matchAll(/grid-template-columns:\s*([^;]+);/g)].map((m) => m[1])) {
    assert.doesNotMatch(track.replace(/minmax\([^()]*(\([^()]*\)[^()]*)*\)/g, ""), /\b1fr\b/, "a bare 1fr track can overflow: " + track);
  }
  assert.match(css, /font-variant-numeric:\s*tabular-nums/);
  assert.match(css, /prefers-reduced-motion/);
  // Every class the script draws with has a rule.
  const js = fs.readFileSync(bundlePath, "utf8");
  const used = new Set([...js.matchAll(/hq-pro-[a-z0-9-]+/g)].map((m) => m[0]).filter((name) => !/-$/.test(name)));
  const styled = new Set([...css.matchAll(/\.(hq-pro-[a-z0-9-]*[a-z0-9])/g)].map((m) => m[1]));
  // Not classes: the start of an element id, a variable, and one hook that needs no rule of its own.
  const exempt = new Set(["hq-pro-tab", "hq-pro-panel", "hq-pro-kb", "hq-pro-quiet"]);
  for (const name of used) {
    if (exempt.has(name)) continue;
    assert.ok(styled.has(name), "no rule for ." + name);
  }
  for (const name of styled) assert.ok(used.has(name), "a rule nothing uses: ." + name);
});

test("the script keeps its promises: no native time or number boxes, no host toast, drawn icons", () => {
  const js = fs.readFileSync(bundlePath, "utf8");
  assert.doesNotMatch(js, /type:\s*"(time|number)"/);
  assert.doesNotMatch(js, /useToast|showToast/);
  assert.doesNotMatch(js, /busy,\s*setBusy/);
  assert.match(js, /stroke|hq-pro-icon/);
  for (const icon of ["sunrise", "sun", "radar", "moon", "bubble", "lightbulb", "magnifier", "check", "check-circle", "shield-check",
    "calendar", "doc", "repeat", "hourglass", "return", "person", "play", "eye", "eye-slash", "ellipsis", "plus", "chevron", "x",
    "copy", "sliders", "thumb-up", "thumb-down", "clock", "warning"]) {
    assert.match(js, new RegExp(`(^|[\\s{,])("${icon}"|${icon}):\\s*\\[`, "m"), "icon: " + icon);
  }
});
