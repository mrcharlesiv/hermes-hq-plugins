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
  const hooks = [];
  let cursor = 0;
  let effects = [];
  let onDirty = () => {};

  function reset() {
    cursor = 0;
  }

  function useState(init) {
    const idx = cursor++;
    if (!(idx in hooks)) hooks[idx] = typeof init === "function" ? init() : init;
    const set = (next) => {
      hooks[idx] = typeof next === "function" ? next(hooks[idx]) : next;
      onDirty();
    };
    return [hooks[idx], set];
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
    if (typeof node.type === "function") return renderTree(node.type(node.props));
    return {
      type: node.type,
      props: node.props,
      children: renderTree(node.props.children),
    };
  }

  return {
    React: { Fragment, createElement, useState, useEffect, useCallback },
    hooks: { useState, useEffect, useCallback },
    mount(Component) {
      let tree = null;
      const run = () => {
        reset();
        effects = [];
        tree = renderTree(createElement(Component, {}));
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

function loadPage(fetchHandler) {
  const mini = makeMiniReact();
  let Registered = null;
  const sandbox = {
    URLSearchParams,
    window: {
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

  // Switch to Setup tab and toggle Allow Bots to Write
  const setupTab = findAll(app.tree, (n) => n.type === "button" && textOf(n).trim() === "Setup")[0];
  setupTab.props.onClick();
  await new Promise((r) => setTimeout(r, 10));
  const writeSwitch = findAll(app.tree, (n) => n.type === "button" && n.props["aria-label"] === "Allow Bots to Write")[0];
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
