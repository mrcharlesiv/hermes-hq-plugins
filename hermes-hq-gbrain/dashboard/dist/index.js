/* GBrain in Hermes HQ and the standalone Hermes dashboard. The host SDK supplies
 * React and the authenticated, profile-bound transport. No remote assets. */
(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;
  const { React } = SDK;
  const { createElement: h, Fragment, useState, useEffect, useRef, useLayoutEffect } = React;
  const inHQ = !!(window.__HQ_HOST__ || window.__HQ_PAGE__);
  const readOnly = window.__HQ_PAGE__?.readOnly === true;
  const plugin = "hermes-hq-gbrain";
  const tabs = { search: "Search", pages: "Pages", facts: "Facts", setup: "Setup" };
  const modes = { keyword: "Keyword", hybrid: "Hybrid" };
  const types = { "": "All", person: "People", company: "Companies", project: "Projects", meeting: "Meetings" };
  const guide = "https://github.com/garrytan/gbrain#self-hosted";

  async function api(path, method = "GET", body) {
    if (readOnly && method !== "GET") throw new Error("This connection is read-only.");
    const options = body === undefined ? { method } : {
      method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    };
    const data = await SDK.fetchJSON("/api/plugins/" + plugin + path, options);
    // CLI errors can arrive in a successful HTTP response, including on /facts.
    if (!data || data.ok === false ||
        (path === "/status" && (typeof data.installed !== "boolean" || typeof data.ready !== "boolean"))) {
      throw new Error(data?.error || "GBrain couldn’t finish this request.");
    }
    return data;
  }

  // A result belongs to the submitted filters, never to the text being typed.
  // Keep the last successful read during a refresh, and ignore late responses.
  function useRead() {
    const [state, set] = useState({});
    const generation = useRef(0);
    async function load(path, scope) {
      const id = ++generation.current;
      set(prev => ({ path, scope, busy: true, data: prev.path === path ? prev.data : null }));
      try {
        const data = await api(path);
        if (id === generation.current) set({ path, scope, data });
      } catch (error) {
        if (id === generation.current) {
          set(prev => ({ ...prev, busy: false, error: error.message || "Couldn’t reach GBrain." }));
        }
      }
    }
    function reset(next = {}) {
      ++generation.current;
      set(next);
    }
    return { ...state, load, reset, retry: () => load(state.path, state.scope) };
  }

  // Lock synchronously, before the next render can disable the control.
  function useAction() {
    const lock = useRef(false);
    const [busy, setBusy] = useState("");
    const [failure, setFailure] = useState(null);
    async function run(key, action) {
      if (lock.current) return;
      lock.current = true;
      setFailure(null);
      setBusy(key);
      try {
        await action();
      } catch (err) {
        setFailure({ key, text: err.message || "Couldn’t reach GBrain. Check your connection." });
      } finally {
        lock.current = false;
        setBusy("");
      }
    }
    return { busy, failure, run, clearError: () => setFailure(null) };
  }

  function pageCount(data) {
    const stats = data.stats;
    return stats?.total_pages ?? stats?.pages ?? stats?.distinct_slugs;
  }

  function statusText(data) {
    const count = pageCount(data);
    if (typeof count === "number") return "Ready · " + count + (count === 1 ? " page" : " pages");
    return "Ready";
  }

  function button(label, onClick, options = {}) {
    return h("button", {
      type: "button", className: "hq-gb-btn", onClick, ...options,
    }, label);
  }

  function message(text, error = false, retry) {
    if (!text) return null;
    return h("div", { role: error ? "alert" : "status", className: "hq-gb-notice" + (error ? " is-error" : "") },
      h("span", null, text), retry && button("Try Again", retry));
  }

  function Progress({ text }) {
    const [slow, setSlow] = useState(false);
    useEffect(() => {
      const timer = window.setTimeout(() => setSlow(true), 6000);
      return () => window.clearTimeout(timer);
    }, [text]);
    return h("p", { className: "hq-gb-progress", role: "status" },
      slow ? text + " Still waiting for the Hermes host." : text);
  }

  function progress(text) {
    return h(Progress, { key: text, text });
  }

  function readState(request, activity) {
    if (request.busy) return progress(activity);
    if (request.error) return message(request.error, true, request.retry);
    return null;
  }

  function Tabs({ tab, onChange }) {
    function keyDown(e) {
      const keys = Object.keys(tabs);
      const index = keys.indexOf(e.currentTarget.dataset.tab);
      const rtl = getComputedStyle(e.currentTarget).direction === "rtl";
      let next;
      if (e.key === "Home") next = 0;
      else if (e.key === "End") next = keys.length - 1;
      else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        next = (index + ((e.key === "ArrowRight") !== rtl ? 1 : -1) + keys.length) % keys.length;
      } else return;
      e.preventDefault();
      e.currentTarget.parentElement.children[next].focus();
      onChange(keys[next]);
    }
    return h("div", { className: "hq-gb-tabs", role: "tablist", "aria-label": "GBrain" },
      Object.entries(tabs).map(([key, label]) => button(label, () => onChange(key), {
        key, role: "tab", id: "gb-tab-" + key, "data-tab": key, "aria-controls": "gb-content",
        "aria-selected": key === tab, tabIndex: key === tab ? 0 : -1, onKeyDown: keyDown, className: "hq-gb-tab",
      })));
  }

  function choices(label, options, selected, onChange) {
    return h("div", { className: "hq-gb-choices", role: "group", "aria-label": label },
      Object.entries(options).map(([value, title]) => button(title, () => onChange(value), {
        key: title, className: "hq-gb-chip", "aria-pressed": value === selected,
      })));
  }

  function searchBar(label, value, onChange, action, submit, disabled, extra) {
    return h("form", {
      className: "hq-gb-form", role: "search", "aria-label": label,
      onSubmit(e) { e.preventDefault(); if (!disabled) submit(); },
    },
    h("div", { className: "hq-gb-actions" },
      h("input", {
        className: "hq-gb-input", type: "search", placeholder: label, "aria-label": label,
        maxLength: 500, autoComplete: "off", value, onChange: e => onChange(e.target.value),
      }),
      button(action, undefined, { type: "submit", disabled, className: "hq-gb-btn is-primary" })),
    extra);
  }

  function toggle(key, label, description, checked, disabled, onChange) {
    return h("div", { className: "hq-gb-setting" },
      h("div", null, h("strong", null, label),
        h("p", { className: "hq-gb-detail", id: "gb-info-" + key }, description)),
      button(null, () => onChange(!checked), {
        role: "switch", className: "hq-gb-switch", "aria-label": label, "aria-checked": checked,
        "aria-describedby": "gb-info-" + key, disabled,
      }));
  }

  function Meta({ fields }) {
    const description = fields.filter(Boolean).join(" · ");
    return description ? h("span", { className: "hq-gb-detail" }, description) : null;
  }

  function dateLabel(timestamp) {
    if (!timestamp) return "";
    const value = new Date(timestamp);
    if (Number.isNaN(value.getTime())) return "";
    // GBrain timeline entries at midnight UTC represent a calendar date.
    const day = /^\d{4}-\d{2}-\d{2}(?:T00:00:00(?:\.0+)?Z)?$/.test(timestamp);
    return value.toLocaleDateString(undefined, { dateStyle: "medium", timeZone: day ? "UTC" : undefined });
  }

  // Resolve wiki links against the server's actual graph. Unknown destinations
  // remain text. No page-supplied HTML, external links or script run here.
  const wikiLink = /\[\[([^\]\n|]{1,250})(?:\|([^\]\n]{1,250}))?\]\]/g;
  function wikiText(text) {
    return text.replace(wikiLink, (_, slug, alias) => alias || slug);
  }

  function PageText({ text, page, open }) {
    const links = [...(page.backlinks || []), ...(page.neighbors || [])];
    const parts = [];
    let start = 0;
    for (const match of text.matchAll(wikiLink)) {
      const [, slug, alias] = match;
      const target = links.find(link => link.slug === slug);
      const label = alias || target?.title || slug;
      parts.push(text.slice(start, match.index), target
        ? button(label, e => open(target, e.currentTarget), { key: match.index, className: "hq-gb-inline" })
        : label);
      start = match.index + match[0].length;
    }
    parts.push(text.slice(start));
    return h("div", { className: "hq-gb-prose" }, parts);
  }

  function typeLabel(type) {
    return type && type[0].toUpperCase() + type.slice(1).replaceAll("_", " ");
  }

  function PageRows({ rows, open }) {
    return h("div", { className: "hq-gb-list" }, rows.map((page, i) => {
      const actionable = !!page.slug;
      return h(actionable ? "button" : "div", {
        key: i, className: "hq-gb-row",
        ...(actionable ? { type: "button", onClick: () => open(page) } : {}),
      },
      h("strong", null, page.title || page.slug),
      h(Meta, { fields: [typeLabel(page.type), page.source_id !== "default" && page.source_id, dateLabel(page.updated_at)] }),
      page.title && page.title !== page.slug && h("span", { className: "hq-gb-path", dir: "ltr" },
        h("bdi", null, page.slug)),
      page.snippet && h("span", { className: actionable ? "hq-gb-snippet" : undefined }, wikiText(page.snippet)));
    }));
  }

  function FactRows({ rows }) {
    return h("div", { className: "hq-gb-list" }, rows.map((f, i) =>
      h("div", { className: "hq-gb-row", key: f.id || i },
        h("span", null, f.fact),
        h(Meta, { fields: [f.entity, f.kind !== "fact" && f.kind, f.provenance, dateLabel(f.created_at),
          f.visibility === "private" ? "Private" : f.visibility === "world" ? "Shared" : ""] }))));
  }

  // Native modal semantics make the background inert and return keyboard focus
  // to the opener. The browser handles Escape through the same cancel path.
  function Sheet({ title, onClose, back, busy, children }) {
    const dialog = useRef(null);
    useLayoutEffect(() => {
      const node = dialog.current;
      if (!node) return;
      node.showModal();
      return () => node.close();
    }, []);
    return h("dialog", {
      className: "hq-gb-sheet", ref: dialog, "aria-labelledby": "gb-sheet-title",
      onCancel(e) { e.preventDefault(); if (!busy) onClose(); },
    },
    h("div", { className: "hq-gb-sheet-head" },
      back && button("Back", back),
      h("h2", { id: "gb-sheet-title" }, title),
      button(busy === undefined ? "Close" : "Cancel", onClose, { disabled: !!busy })),
    children);
  }

  function pageLinks(title, links, open) {
    if (!links?.length) return null;
    return h("section", null,
      h("h3", null, title),
      h("div", { className: "hq-gb-choices" },
        links.map((item, i) => button(item.title || item.slug, e => open(item, e.currentTarget), {
          className: "hq-gb-chip", key: i,
        }))));
  }

  function pagePath(page) {
    const path = "/pages/" + page.slug.split("/").map(encodeURIComponent).join("/");
    return page.source_id ? path + "?source_id=" + encodeURIComponent(page.source_id) : path;
  }

  function Reader({ selected, onClose }) {
    const current = useRead();
    const [history, setHistory] = useState([]);
    const body = useRef(null);
    const restore = useRef(null);
    useEffect(() => { current.load(pagePath(selected), selected.title || selected.slug); }, [selected]);
    useLayoutEffect(() => {
      const element = body.current;
      if (!element) return;
      const previous = restore.current;
      restore.current = null;
      element.scrollTop = previous?.offset || 0;
      const target = previous && element.querySelectorAll("button")[previous.index];
      (target || element).focus({ preventScroll: true });
    }, [current.path]);

    function follow(next, opener) {
      const container = body.current;
      setHistory([...history, {
        path: current.path, scope: current.scope, data: current.data,
        offset: container?.scrollTop, index: container && [...container.querySelectorAll("button")].indexOf(opener),
      }]);
      current.load(pagePath(next), next.title || next.slug);
    }

    function goBack() {
      const previous = history[history.length - 1];
      setHistory(history.slice(0, -1));
      restore.current = previous;
      current.reset({ path: previous.path, scope: previous.scope, data: previous.data });
    }

    const page = current.data;
    const truth = page?.compiled_truth ?? page?.content;
    return h(Sheet, { title: page?.title || current.scope || selected.title || selected.slug, onClose, back: history.length ? goBack : null },
      h("div", { ref: body, className: "hq-gb-sheet-body", tabIndex: -1 },
        readState(current, "Opening page…"),
        page && h(Fragment, null,
          h(Meta, { fields: [typeLabel(page.type), page.title !== page.slug && page.slug, page.source_id !== "default" && page.source_id, ...(page.tags || []).map(t => "#" + t)] }),
          page.warnings?.length ? message(page.warnings.join(" "), true, current.retry) : null,
          truth && h("section", null, h("h3", null, "Compiled Truth"),
            h(PageText, { text: truth, page, open: follow })),
          page.facts?.length > 0 && h("section", null, h("h3", null, "Facts"), h(FactRows, { rows: page.facts })),
          !truth && !page.facts?.length && !page.timeline?.length && !page.timeline_markdown &&
            h("p", { className: "hq-gb-detail" }, "This page is empty."),
          page.timeline?.length ? h("section", null, h("h3", null, "Timeline"),
            page.timeline.map((entry, i) => h("div", { className: "hq-gb-entry", key: i },
              h(Meta, { fields: [dateLabel(entry.date) || entry.date] }), h(PageText, { text: entry.text || "", page, open: follow }))))
            : page.timeline_markdown && h("section", null, h("h3", null, "Timeline"),
              h(PageText, { text: page.timeline_markdown.replace(/^##\s+Timeline\s*/i, ""), page, open: follow })),
          pageLinks("Backlinks", page.backlinks, follow),
          pageLinks("Connected Pages", page.neighbors, follow))));
  }

  function Remember({ onClose, onSaved }) {
    const [fact, setFact] = useState("");
    const [entity, setEntity] = useState("");
    const [shared, setShared] = useState(false);
    const save = useAction();
    function submit(e) {
      e.preventDefault();
      if (!fact.trim()) return;
      save.run("save", async () => {
        const response = await api("/facts", "POST", {
          fact: fact.trim(), entity: entity.trim(), provenance: "Hermes HQ",
          visibility: shared ? "world" : "private",
        });
        onSaved(response.result);
      });
    }
    return h(Sheet, { title: "Remember a Fact", onClose, busy: !!save.busy },
      h("form", { className: "hq-gb-sheet-body", onSubmit: submit },
        h("label", null, "Fact",
          h("textarea", { className: "hq-gb-input", rows: 4, required: true, value: fact, maxLength: 2000,
            readOnly: !!save.busy, onChange: e => setFact(e.target.value) })),
        h("label", null, "Person or topic (optional)",
          h("input", { className: "hq-gb-input", value: entity, maxLength: 160, placeholder: "e.g. projects/launch",
            readOnly: !!save.busy, onChange: e => setEntity(e.target.value) })),
        toggle("share", "Share with connected agents", "People with access to this database can see private facts. Sharing also lets connected agents recall this fact.",
          shared, !!save.busy, setShared),
        message(save.failure?.text, true),
        save.busy && progress("Saving fact…"),
        button("Save to GBrain", undefined, { className: "hq-gb-btn is-primary", type: "submit",
          disabled: !!save.busy || !fact.trim() })));
  }

  function SetupCommand({ command, label }) {
    const code = useRef(null);
    const [feedback, setFeedback] = useState("");
    async function copy() {
      try {
        await window.navigator.clipboard.writeText(command);
        setFeedback("Copied.");
      } catch {
        // Custom URL schemes can lack clipboard access. Leave the exact command
        // selected and explain the next step instead of claiming it was copied.
        window.getSelection()?.selectAllChildren(code.current);
        setFeedback("Copy the selected command.");
      }
    }
    return h("div", { className: "hq-gb-command" },
      h("code", { dir: "ltr", ref: code }, command),
      button("Copy", copy, { "aria-label": label }),
      feedback && h("span", { className: "hq-gb-detail", role: "status" }, feedback));
  }

  function SetupGuide({ installed, error, reload, busy }) {
    return h("div", { className: "hq-gb-card" },
      h("h2", null, installed ? "Connect your GBrain database" : "Set up GBrain on your Hermes host"),
      installed
        ? h(Fragment, null, message(error || "GBrain couldn’t open the database.", true),
          h("p", null, "If you already use GBrain, check its configuration on the computer running Hermes."))
        : h(Fragment, null,
          h("p", null, "The plugin is active. Install GBrain on the computer running Hermes, using Bun and the same user account as Hermes."),
          h(SetupCommand, { label: "Copy install command", command: "bun install -g github:garrytan/gbrain#stable" }),
          h("p", { className: "hq-gb-detail" }, "Use the GitHub release. The npm package named gbrain is unrelated.")),
      h("p", null, "If you’re starting a new database, run this once to use local storage without an API key."),
      h(SetupCommand, { label: "Copy database command", command: "gbrain init --pglite --no-embedding" }),
      h("div", { className: "hq-gb-actions" },
        button("Check Again", reload, { disabled: busy, className: "hq-gb-btn is-primary" }),
        h("a", { href: guide, rel: "noreferrer", target: "_blank" }, "GBrain setup guide")));
  }

  function Health({ data }) {
    if (!data) return null;
    const issues = (data.checks || []).filter(check => check.status === "fail" || check.status === "warn");
    return h("div", { role: "status" },
      h("strong", null, data.score != null ? "Health score " + data.score : "Health check complete"),
      issues.map((issue, i) => h("p", { key: i }, [issue.name, issue.message].filter(Boolean).join(" · "))));
  }

  function Setup({ status, checking, reload, action, update, sync, doctor, notice }) {
    const settings = status.settings;
    const busy = !!action.busy || checking;
    const enabled = settings?.enabled === true;
    const [confirmSync, setConfirmSync] = useState(false);
    return h(Fragment, null,
      h("div", { className: "hq-gb-card" },
        h("h2", null, "Database"),
        h(Meta, { fields: [statusText(status), status.engine?.effective_engine || status.engine?.engine, status.cli_version] }),
        h("div", { className: "hq-gb-actions" },
          button("Check Connection", reload, { disabled: busy }),
          button("Run Health Check", doctor.retry, { disabled: busy || doctor.busy }),
          !readOnly && !confirmSync && button("Sync Now", () => setConfirmSync(true), { disabled: busy })),
        confirmSync && h(Fragment, null,
          h("p", null, "Sync updates your database from its Git sources. A local database without Git sources doesn’t need syncing."),
          h("div", { className: "hq-gb-actions" }, button("Cancel", () => setConfirmSync(false)),
            button("Sync Sources", () => { setConfirmSync(false); sync(); }, { disabled: busy, className: "hq-gb-btn is-primary" }))),
        readState(doctor, "Checking GBrain…"),
        h(Health, { data: doctor.data }),
        action.busy === "sync" && progress("Syncing sources…"),
        action.busy !== "settings" && message(notice),
        action.failure?.key === "sync" && message(action.failure.text, true)),
      settings && h("div", { className: "hq-gb-card" },
        h("h2", null, "Bot Access"),
        h("p", { className: "hq-gb-detail" }, "These settings apply to this bot. Bots connected to the same GBrain database share its contents."),
        toggle("enabled", "Allow bots to read", "This bot can search pages and recall shared facts. Turning this off also turns off writes and auto-recall.",
          enabled, busy || readOnly, on => update(on ? { enabled: true } : { enabled: false, allow_writes: false, auto_recall: false })),
        toggle("allow_writes", "Allow bots to write", "This bot can save facts and create or replace pages." +
          (readOnly ? "" : " You can save a fact yourself with this off."),
          enabled && !!settings.allow_writes, !enabled || busy || readOnly, on => update({ allow_writes: on })),
        toggle("auto_recall", "Auto-recall in 1:1 chats", "Add relevant shared facts to the context sent to the bot’s model in private chats.",
          enabled && !!settings.auto_recall, !enabled || busy || readOnly, on => update({ auto_recall: on })),
        action.busy === "settings" && progress("Saving bot access…"),
        action.failure?.key === "settings" && message(action.failure.text, true)),
      h("div", { className: "hq-gb-card" },
        h("h2", null, "Proactivity"),
        h("p", null, "Check-ins can read GBrain separately. To allow this in Hermes HQ, go to Settings → Proactivity (Beta) → What It May Read → GBrain Knowledge Base.")));
  }

  function GBrainPage() {
    const status = useRead();
    const recent = useRead();
    const pages = useRead();
    const search = useRead();
    const facts = useRead();
    const doctor = useRead();
    const action = useAction();
    const [tab, setTab] = useState("search");
    const [query, setQuery] = useState("");
    const [mode, setMode] = useState("keyword");
    const [pageQuery, setPageQuery] = useState("");
    const [type, setType] = useState("");
    const [question, setQuestion] = useState("");
    const [selected, openPage] = useState(null);
    const [remember, setRemember] = useState(false);
    const [savedNotice, setSavedNotice] = useState("");
    const [syncNotice, setSyncNotice] = useState("");
    const ready = status.data?.installed && status.data.ready;
    const showRecent = ready && tab === "search" && !search.path && pageCount(status.data) > 0;
    const canSave = !readOnly && status.data?.supports_private_facts === true;
    const reload = () => status.load("/status");

    function browse(selected = type, q = pageQuery.trim()) {
      const params = new URLSearchParams({ limit: "50" });
      if (q) params.set("q", q);
      if (selected) params.set("type", selected);
      pages.load("/pages?" + params, [types[selected], q && "“" + q + "”"].filter(Boolean).join(" · "));
    }

    function recall(q = question.trim()) {
      const params = new URLSearchParams({ limit: "25" });
      if (q) params.set("q", q);
      facts.load("/facts?" + params, q ? "“" + q + "”" : "Saved facts");
    }

    useEffect(() => { reload(); }, []);
    useEffect(() => {
      if (!ready) return;
      if (showRecent && !recent.path) recent.load("/pages?limit=5");
      if (tab === "pages" && !pages.path) browse();
      if (tab === "facts" && !facts.path) recall();
    }, [tab, ready, showRecent, recent.path, pages.path, facts.path]);

    function selectTab(next) {
      if (next === tab) return;
      setTab(next);
      setSavedNotice("");
      if (next !== "setup") {
        setSyncNotice("");
        action.clearError();
      }
    }

    function runSearch(selected = mode) {
      const q = query.trim();
      if (!q) return;
      const params = new URLSearchParams({ q, mode: selected, limit: "12" });
      search.load("/search?" + params, modes[selected] + " · “" + q + "”");
    }

    function update(patch) {
      action.run("settings", async () => {
        setSyncNotice("");
        const next = await api("/settings", "PATCH", patch);
        status.reset({ data: { ...status.data, ...next }, path: "/status" });
      });
    }

    function sync() {
      action.run("sync", async () => {
        setSyncNotice("");
        await api("/sync", "POST");
        setSyncNotice("Sync complete.");
        recent.reset();
        pages.reset();
        search.reset();
        facts.reset();
        doctor.reset();
        await reload();
      });
    }

    function saved(result) {
      setRemember(false);
      setSavedNotice(result?.status_text || "Saved to GBrain.");
      recent.reset();
      search.reset();
      setQuestion("");
      recall("");
    }

    function searchPanel() {
      const rows = search.data?.results || [];
      const matches = search.data?.facts || [];
      return h(Fragment, null,
        searchBar("Search GBrain", query, text => {
          setQuery(text);
          if (!text.trim()) search.reset();
        }, "Search", () => runSearch(), search.busy || !query.trim(),
        choices("Search mode", modes, mode, next => {
          if (next !== mode) { setMode(next); search.reset(); }
        })),
        mode === "hybrid" && h("p", { className: "hq-gb-detail" },
          "Hybrid search also looks for related ideas. Your host’s embedding provider may receive your search text."),
        !search.path && h("div", { className: "hq-gb-section-head" },
          h("h2", null, showRecent ? "Recent Pages" : "Your GBrain"),
          h("span", { className: "hq-gb-detail" }, statusText(status.data))),
        showRecent && readState(recent, "Loading recent pages…"),
        showRecent && recent.data?.pages?.length > 0 && h(PageRows, { rows: recent.data.pages, open: openPage }),
        !search.path && (!showRecent || recent.data?.pages?.length === 0) && h("div", { className: "hq-gb-card" },
          h("p", null, "Search for a name, project or phrase. You can also browse pages or recall saved facts."),
          h("div", { className: "hq-gb-actions" },
            button("Browse Pages", () => selectTab("pages")),
            button("View Facts", () => selectTab("facts")))),
        search.scope && h("h2", null, search.scope),
        readState(search, "Searching GBrain…"),
        search.data && !search.error && !search.busy && !rows.length && !matches.length && h("p", { role: "status" }, "No matches. Try fewer words or a different search mode."),
        rows.length > 0 && h(Fragment, null, h("h3", null, "Pages (" + rows.length + ")"), h(PageRows, { rows, open: openPage })),
        matches.length > 0 && h(Fragment, null, h("h3", null, "Matching Facts (" + matches.length + ")"), h(FactRows, { rows: matches })));
    }

    function pagesPanel() {
      const rows = pages.data?.pages || [];
      return h(Fragment, null,
        searchBar("Filter pages by name", pageQuery, text => {
          setPageQuery(text);
          if (!text.trim()) browse(type, "");
        }, "Filter", () => browse(), pages.busy,
        choices("Page type", types, type, next => { setType(next); browse(next); })),
        pages.scope && h("h2", null, pages.scope === types[""] ? "All Pages" : pages.scope),
        readState(pages, "Loading pages…"),
        rows.length > 0 && h(PageRows, { rows, open: openPage }),
        pages.data && !pages.error && !pages.busy && !rows.length && (pages.scope !== types[""]
          ? h("p", { role: "status" }, "No pages match. Choose All to remove the type filter, or clear the search field.")
          : h("div", { className: "hq-gb-card" }, h("h2", null, "No pages yet"),
            h("p", null, "Import a folder of Markdown notes on the computer running Hermes. After the import, tap Filter to check again."),
            h("a", { href: guide, target: "_blank", rel: "noreferrer" }, "How to import notes"))));
    }

    function factsPanel() {
      const rows = facts.data?.facts || [];
      return h(Fragment, null,
        searchBar("Ask about saved facts", question, text => {
          setQuestion(text);
          if (!text.trim()) recall("");
        }, "Recall", () => recall(), facts.busy),
        h("div", { className: "hq-gb-section-head" },
          h("h2", null, facts.scope || "Saved facts"),
          canSave && button("Remember", () => { setSavedNotice(""); setRemember(true); }, { className: "hq-gb-btn is-primary" })),
        !canSave && !readOnly && message("Update the GBrain plugin to save facts with privacy controls."),
        message(savedNotice),
        readState(facts, "Recalling facts…"),
        rows.length > 0 && h(FactRows, { rows }),
        facts.data && !facts.error && !facts.busy && !rows.length && h("p", { role: "status" }, facts.scope === "Saved facts"
          ? (canSave ? "No facts yet. Choose Remember to add one." : "No saved facts yet.")
          : "No facts match. Clear the question to see all saved facts."));
    }

    return h("div", { className: "hq-gb-root" },
      h("div", { className: "hq-gb-page" },
        !inHQ && h("h1", null, "GBrain"),
        readOnly && h("p", { className: "hq-gb-detail" }, "Read-only connection. You can browse and search, but can’t save facts, change bot access or sync."),
        readState(status, "Checking the GBrain connection…"),
        status.data && !ready && h(SetupGuide, { ...status.data, busy: status.busy, reload }),
        ready && h(Fragment, null,
          h(Tabs, { tab, onChange: selectTab }),
          h("div", { role: "tabpanel", id: "gb-content", "aria-labelledby": "gb-tab-" + tab, className: "hq-gb-panel" },
            tab === "search" && searchPanel(),
            tab === "pages" && pagesPanel(),
            tab === "facts" && factsPanel(),
            tab === "setup" && h(Setup, { status: status.data, checking: !!status.busy, reload, action, update, sync, notice: syncNotice,
              doctor: { ...doctor, retry: () => doctor.load("/doctor") } })))),
      selected && h(Reader, { selected, onClose: () => openPage(null) }),
      remember && canSave && h(Remember, { onClose: () => setRemember(false), onSaved: saved }));
  }

  window.__HERMES_PLUGINS__.register(plugin, GBrainPage);
})();
