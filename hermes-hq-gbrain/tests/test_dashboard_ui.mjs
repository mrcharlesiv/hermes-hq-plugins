// Node UI test for hermes-hq-gbrain/dashboard/dist/index.js without a browser.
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

function makeMiniReact() {
  const Fragment = Symbol("Fragment");
  // State belongs to one mounted component. A transient progress indicator
  // must never reuse a draft's hooks when its sibling is removed.
  const instances = new Map();
  const seen = new Map();
  let hooks;
  let cursor = 0;
  let effects = [];
  let onDirty = () => {};

  function useState(init) {
    const idx = cursor++;
    const state = hooks;
    if (!(idx in state)) state[idx] = typeof init === "function" ? init() : init;
    const set = (next) => {
      state[idx] = typeof next === "function" ? next(state[idx]) : next;
      onDirty();
    };
    return [state[idx], set];
  }

  function useEffect(fn, deps) {
    const idx = cursor++;
    const prev = hooks[idx];
    const changed = !prev || !deps || deps.length !== prev.length || deps.some((v, i) => !Object.is(v, prev[i]));
    if (changed) {
      hooks[idx] = deps || null;
      effects.push(fn);
    }
  }

  function useCallback(fn, deps) {
    const idx = cursor++;
    const prev = hooks[idx];
    const changed = !prev || !deps || deps.length !== prev.deps.length || deps.some((v, i) => !Object.is(v, prev.deps[i]));
    if (changed) hooks[idx] = { fn, deps: deps || [] };
    return hooks[idx].fn;
  }

  function createElement(type, props, ...children) {
    return { type, props: Object.assign({}, props, { children }) };
  }

  function renderTree(node) {
    if (node == null || typeof node === "boolean" || typeof node === "string" || typeof node === "number") {
      return node;
    }
    if (Array.isArray(node)) return node.flat().map(renderTree);
    if (node.type === Fragment) return renderTree(node.props.children);
    if (typeof node.type === "function") {
      const index = seen.get(node.type) || 0;
      seen.set(node.type, index + 1);
      if (!instances.has(node.type)) instances.set(node.type, []);
      hooks = instances.get(node.type)[index] ??= [];
      cursor = 0;
      return renderTree(node.type(node.props));
    }
    return {
      type: node.type,
      props: node.props,
      children: renderTree(node.props.children),
    };
  }

  return {
    React: { Fragment, createElement, useState, useEffect, useCallback, useLayoutEffect: useEffect, useRef: init => useState(() => ({ current: init }))[0] },
    hooks: { useState, useEffect, useCallback },
    mount(Component) {
      let tree = null;
      const run = () => {
        seen.clear();
        effects = [];
        tree = renderTree(createElement(Component, {}));
        for (const [component, group] of instances) group.length = seen.get(component) || 0;
        const pending = effects.slice();
        effects = [];
        for (const fn of pending) fn();
      };
      onDirty = run;
      run();
      return {
        get tree() {
          return tree;
        },
        rerender: run,
      };
    },
  };
}

function textOf(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join(" ");
  return textOf(node.children);
}

function findAll(node, pred, acc = []) {
  if (!node || typeof node !== "object") return acc;
  if (Array.isArray(node)) {
    for (const item of node) findAll(item, pred, acc);
    return acc;
  }
  if (pred(node)) acc.push(node);
  if (node.children) findAll(node.children, pred, acc);
  return acc;
}

function loadPage(fetchHandler, page = {}) {
  const mini = makeMiniReact();
  let Registered = null;
  const sandbox = {
    URLSearchParams,
    window: {
      setTimeout: () => 0,
      clearTimeout() {},
      __HQ_PAGE__: page,
      __HERMES_PLUGIN_SDK__: {
        React: mini.React,
        hooks: mini.hooks,
        fetchJSON: fetchHandler,
      },
      __HERMES_PLUGINS__: {
        register(name, component) {
          assert.equal(name, "hermes-hq-gbrain");
          Registered = component;
        },
      },
    },
  };
  vm.runInNewContext(fs.readFileSync(bundlePath, "utf8"), sandbox);
  assert.ok(Registered, "GBrainPage should register itself");
  return mini.mount(Registered);
}

function click(app, label) {
  const control = findAll(app.tree, n => n.type === "button" && textOf(n).trim() === label)[0];
  assert.ok(control, "missing button " + label);
  assert.ok(!control.props.disabled, "disabled button " + label);
  control.props.onClick({});
}

test("renders Ready header, runs search, opens page reader, and toggles allow_writes", async () => {
  const requests = [];
  let allowWrites = false;
  const app = loadPage(async (url, opts) => {
    requests.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body });
    if (url.endsWith("/status")) {
      return {
        installed: true,
        ready: true,
        cli_version: "gbrain 0.60.823.0",
        engine: { engine: "pglite" },
        stats: { total_pages: 42 },
        settings: { enabled: true, allow_writes: allowWrites, auto_recall: false },
      };
    }
    if (url.includes("/search?")) {
      return {
        ok: true,
        results: [{ slug: "people/alice-example", title: "Alice Example", type: "person", snippet: "Leads Acme." }],
        facts: [{ id: "f-1", fact: "Prefers concise updates", entity: "people/alice-example" }],
      };
    }
    if (url.includes("/pages/people/alice-example")) {
      return {
        ok: true,
        slug: "people/alice-example",
        title: "Alice Example",
        type: "person",
        compiled_truth: "Alice leads engineering at Acme.",
        timeline: [{ date: "2026-03-01", text: "Kickoff" }],
        backlinks: [{ slug: "companies/acme", title: "Acme", link_type: "works_at" }],
        neighbors: [],
        tags: ["vip"],
      };
    }
    if (url.endsWith("/settings")) {
      const parsed = JSON.parse(opts.body);
      allowWrites = !!parsed.allow_writes;
      return {
        installed: true,
        ready: true,
        cli_version: "gbrain 0.60.823.0",
        stats: { total_pages: 42 },
        settings: { enabled: true, allow_writes: allowWrites, auto_recall: false },
      };
    }
    return { ok: true };
  });

  await new Promise((r) => setTimeout(r, 10));
  assert.match(textOf(app.tree), /Ready · 42 pages/);

  // Type query and submit search form
  const input = findAll(app.tree, (n) => n.type === "input")[0];
  input.props.onChange({ target: { value: "Alice" } });
  const form = findAll(app.tree, (n) => n.type === "form")[0];
  form.props.onSubmit({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
  assert.match(textOf(app.tree), /Alice Example/);

  // Click result row to open Page Reader
  const row = findAll(app.tree, (n) => n.type === "button" && n.props.className === "hq-gb-row")[0];
  row.props.onClick();
  await new Promise((r) => setTimeout(r, 10));
  assert.match(textOf(app.tree), /Compiled Truth/);
  assert.match(textOf(app.tree), /Alice leads engineering at Acme/);

  // Close the reader, then switch to Setup and toggle Allow bots to write
  click(app, "Close");
  const setupTab = findAll(app.tree, (n) => n.type === "button" && textOf(n).trim() === "Setup")[0];
  setupTab.props.onClick();
  await new Promise((r) => setTimeout(r, 10));
  const writeSwitch = findAll(app.tree, (n) => n.type === "button" && n.props["aria-label"] === "Allow bots to write")[0];
  writeSwitch.props.onClick();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(allowWrites, true);
  assert.ok(requests.some((r) => r.method === "PATCH" && r.url.endsWith("/settings")));
});

test("stylesheet uses host tokens and never uses 100vw", () => {
  const css = fs.readFileSync(stylePath, "utf8");
  assert.match(css, /--hq-bg/);
  assert.match(css, /--hq-text-min/);
  assert.doesNotMatch(css, /100vw/);
});

const flush = () => new Promise(resolve => setImmediate(resolve));
const ready = {
  installed: true, ready: true, supports_private_facts: true,
  stats: { total_pages: 3 }, settings: { enabled: true, allow_writes: false, auto_recall: false },
};
const byType = (app, type) => findAll(app.tree, n => n.type === type);
const byRole = (app, role) => findAll(app.tree, n => n.props?.role === role);
const submit = (app) => byType(app, "form").at(-1).props.onSubmit({ preventDefault() {} });
const change = (input, value) => input.props.onChange({ target: { value } });

test("connection errors retry before empty content, with distinct CLI and database setup paths", async () => {
  let attempt = 0;
  const app = loadPage(async url => {
    assert.ok(url.endsWith("/status"));
    switch (++attempt) {
      case 1: throw new Error("Hermes is offline.");
      case 2: return { installed: false, ready: false };
      case 3: return { installed: true, ready: false, error: "Database unavailable." };
      default: return ready;
    }
  });
  await flush();
  assert.match(textOf(byRole(app, "alert")), /Hermes is offline/);
  assert.equal(byRole(app, "tab").length, 0);
  click(app, "Try Again");
  await flush();
  assert.match(textOf(app.tree), /bun install -g github:garrytan\/gbrain#stable/);
  assert.doesNotMatch(textOf(app.tree), /bun install -g gbrain\b/);
  click(app, "Check Again");
  await flush();
  assert.match(textOf(app.tree), /Database unavailable/);
  assert.match(textOf(app.tree), /gbrain init --pglite --no-embedding/);
  assert.doesNotMatch(textOf(app.tree), /bun install/);
  assert.equal(byType(app, "input").length, 0);
  click(app, "Check Again");
  await flush();
  assert.equal(byRole(app, "tab").length, 4);
  assert.equal(byType(app, "h1").length, 0, "HQ already owns the page title");
  assert.equal(byRole(app, "tab").filter(n => n.props.tabIndex === 0).length, 1);
  assert.equal(byType(app, "input")[0].props["aria-label"], "Search GBrain");
});

test("read-only connections allow browsing and health checks but offer no writes", async () => {
  const methods = [];
  const app = loadPage(async (url, opts) => {
    methods.push(opts.method);
    if (url.endsWith("/status")) return ready;
    if (url.endsWith("/doctor")) return { ok: true, score: 80, checks: [{ name: "Git", status: "warn", message: "Source missing." }] };
    return { ok: true, facts: [{ fact: "Meeting on Friday." }] };
  }, { readOnly: true });
  await flush();
  assert.match(textOf(app.tree), /Read-only connection/);
  click(app, "Facts");
  await flush();
  assert.match(textOf(app.tree), /Meeting on Friday/);
  assert.doesNotMatch(textOf(app.tree), /Remember/);
  click(app, "Setup");
  assert.doesNotMatch(textOf(app.tree), /Sync Now/);
  assert.equal(byRole(app, "switch").length, 3);
  assert.ok(byRole(app, "switch").every(n => n.props.disabled));
  click(app, "Run Health Check");
  await flush();
  assert.match(textOf(app.tree), /Source missing/);
  assert.ok(methods.every(method => method === "GET"));
});

test("facts surface CLI failures, preserve cached rows on refresh errors, and retry the same question", async () => {
  let attempts = 0;
  const app = loadPage(async url => {
    if (url.endsWith("/status")) return ready;
    if (!url.includes("/facts?")) return { ok: true, pages: [] };
    if (++attempts === 1) return { ok: false, error: "Recall unavailable.", facts: [] };
    if (attempts === 3) throw new Error("Refresh failed.");
    return { ok: true, facts: [{ fact: "Draft due Monday." }] };
  });
  await flush();
  click(app, "Facts");
  await flush();
  assert.match(textOf(byRole(app, "alert")), /Recall unavailable/);
  assert.doesNotMatch(textOf(app.tree), /No facts/);
  click(app, "Try Again");
  await flush();
  submit(app);
  await flush();
  assert.match(textOf(app.tree), /Refresh failed/);
  assert.match(textOf(app.tree), /Draft due Monday/);
});

test("newest page filter wins and a linked page opens in the correct source with Back and Close", async () => {
  let finishOld;
  const paths = [];
  const app = loadPage(async url => {
    paths.push(url);
    if (url.endsWith("/status")) return ready;
    if (url.includes("/pages?") && url.includes("type=person")) return new Promise(resolve => { finishOld = resolve; });
    if (url.includes("/pages?") && url.includes("type=project")) {
      return { pages: [{ title: "Launch", slug: "projects/launch", source_id: "notes" }] };
    }
    if (url.endsWith("/pages/projects/launch?source_id=notes")) return {
      title: "Launch", slug: "projects/launch", compiled_truth: "Plan A", warnings: ["Timeline unavailable."],
      backlinks: [{ title: "Design", slug: "projects/design", source_id: "team" }],
    };
    if (url.endsWith("/pages/projects/design?source_id=team")) return { title: "Design", compiled_truth: "Plan B" };
    return { pages: [] };
  });
  await flush();
  click(app, "Pages");
  await flush();
  change(byType(app, "input")[0], "Launch");
  click(app, "People");
  click(app, "Projects");
  await flush();
  finishOld({ pages: [{ title: "Old result", slug: "people/old" }] });
  await flush();
  assert.doesNotMatch(textOf(app.tree), /Old result/);
  assert.match(textOf(app.tree), /Projects · “Launch”/);
  findAll(app.tree, n => n.props?.className === "hq-gb-row")[0].props.onClick();
  await flush();
  assert.match(textOf(byType(app, "dialog")), /Timeline unavailable/);
  click(app, "Design");
  await flush();
  assert.match(textOf(byType(app, "dialog")), /Plan B/);
  click(app, "Back");
  assert.match(textOf(byType(app, "dialog")), /Plan A/);
  assert.equal(paths.filter(p => p.includes("/pages/projects/launch")).length, 1);
  click(app, "Close");
  assert.equal(byType(app, "dialog").length, 0);
  assert.equal(byType(app, "input")[0].props.value, "Launch");
});

test("save locks immediately, retains failed drafts, and shares only with explicit opt-in", async () => {
  const writes = [];
  const app = loadPage(async (url, opts) => {
    if (url.endsWith("/status")) return ready;
    if (opts.method === "POST") {
      writes.push(JSON.parse(opts.body));
      if (writes.length === 1) return { ok: false, error: "Check this fact." };
      return { ok: true };
    }
    return { facts: [] };
  });
  await flush();
  click(app, "Facts");
  await flush();
  click(app, "Remember");
  change(byType(app, "textarea")[0], " Draft due Monday. ");
  const save = byType(app, "form").at(-1).props.onSubmit;
  save({ preventDefault() {} });
  save({ preventDefault() {} });
  await flush();
  assert.deepEqual(writes, [{ fact: "Draft due Monday.", entity: "", provenance: "Hermes HQ", visibility: "private" }]);
  assert.match(textOf(byType(app, "dialog")), /Check this fact/);
  assert.equal(byType(app, "textarea")[0].props.value, " Draft due Monday. ");
  byRole(app, "switch")[0].props.onClick();
  submit(app);
  await flush();
  assert.equal(writes[1].visibility, "world");
  assert.equal(byType(app, "dialog").length, 0);
  assert.match(textOf(app.tree), /Saved to GBrain/);
});

test("older APIs cannot silently ignore private facts, and bot access changes use confirmed state", async () => {
  let writes = 0;
  const app = loadPage(async (url, opts) => {
    if (url.endsWith("/status")) return { ...ready, supports_private_facts: undefined };
    if (opts.method === "PATCH") {
      assert.deepEqual(JSON.parse(opts.body), { enabled: false, allow_writes: false, auto_recall: false });
      if (++writes === 1) throw new Error("Could not save.");
      return { settings: { enabled: false, auto_recall: false, allow_writes: false } };
    }
    return { facts: [] };
  });
  await flush();
  click(app, "Facts");
  await flush();
  assert.match(textOf(app.tree), /Update the GBrain plugin/);
  assert.doesNotMatch(textOf(app.tree), /Remember/);
  click(app, "Setup");
  byRole(app, "switch")[0].props.onClick();
  await flush();
  assert.match(textOf(app.tree), /Could not save/);
  assert.equal(byRole(app, "switch")[0].props["aria-checked"], true);
  byRole(app, "switch")[0].props.onClick();
  await flush();
  assert.equal(byRole(app, "switch")[0].props["aria-checked"], false);
  assert.ok(byRole(app, "switch").slice(1).every(n => n.props.disabled));
  assert.match(textOf(app.tree), /Ready · 3 pages/);
});

test("sync requires confirmation and failures never report success", async () => {
  let syncs = 0;
  const app = loadPage(async (url, opts) => {
    if (url.endsWith("/sync")) {
      assert.equal(opts.method, "POST");
      syncs++;
      return { ok: false, error: "No Git sources." };
    }
    return ready;
  });
  await flush();
  click(app, "Setup");
  click(app, "Sync Now");
  click(app, "Cancel");
  assert.equal(syncs, 0);
  click(app, "Sync Now");
  click(app, "Sync Sources");
  await flush();
  assert.equal(syncs, 1);
  assert.match(textOf(byRole(app, "alert")), /No Git sources/);
  assert.doesNotMatch(textOf(app.tree), /Sync complete/);
});

test("search starts with recent pages and never sends a draft to hybrid until explicitly submitted", async () => {
  const searches = [];
  const app = loadPage(async url => {
    if (url.endsWith("/status")) return ready;
    if (url.includes("/pages?limit=5")) return { pages: [{ title: "Sample", slug: "notes/sample" }] };
    if (url.includes("/search?")) {
      searches.push(new URL(url, "https://example.com").searchParams.get("mode"));
      return { ok: true, results: [], facts: [{ fact: "An exact match." }] };
    }
    throw new Error("Unexpected request");
  });
  await flush();
  assert.match(textOf(app.tree), /Recent Pages.+Sample/);
  change(byType(app, "input")[0], "sample");
  submit(app);
  await flush();
  assert.deepEqual(searches, ["keyword"]);
  assert.match(textOf(app.tree), /An exact match/);
  assert.doesNotMatch(textOf(app.tree), /No matches/);
  click(app, "Hybrid");
  await flush();
  assert.deepEqual(searches, ["keyword"]);
  assert.match(textOf(app.tree), /embedding provider/);
  submit(app);
  await flush();
  assert.deepEqual(searches, ["keyword", "hybrid"]);
});

test("reader displays private fact rows, not a raw ledger, and resolves only known wiki links", async () => {
  const app = loadPage(async url => {
    if (url.endsWith("/status")) return ready;
    if (url.includes("/pages?")) return { pages: [{ title: "Launch", slug: "projects/launch" }] };
    if (url.endsWith("/pages/projects/launch")) return {
      title: "Launch", slug: "projects/launch", compiled_truth: "See [[people/otto|Owner]] and [[unresolved]].",
      neighbors: [{ title: "Otto", slug: "people/otto", source_id: "team" }],
    };
    if (url.endsWith("/pages/people/otto?source_id=team")) return {
      title: "Otto", slug: "people/otto", compiled_truth: "", content: "<raw ledger>",
      facts: [{ fact: "Prefers email.", visibility: "private" }],
    };
    throw new Error("Unexpected request");
  });
  await flush();
  findAll(app.tree, n => n.props?.className === "hq-gb-row")[0].props.onClick();
  await flush();
  assert.match(textOf(byType(app, "dialog")), /unresolved/);
  assert.ok(!byType(app, "button").some(item => textOf(item) === "unresolved"));
  click(app, "Owner");
  await flush();
  assert.match(textOf(byType(app, "dialog")), /Prefers email.+Private/);
  assert.doesNotMatch(textOf(byType(app, "dialog")), /raw ledger|This page is empty/);
});
