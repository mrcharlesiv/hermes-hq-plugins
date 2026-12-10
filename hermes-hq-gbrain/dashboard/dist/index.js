/* hermes-hq-gbrain (Beta): browse, search, recall, and manage your local GBrain
 * knowledge graph inside Hermes HQ (iPhone, Mac, Windows) and Hermes Desktop.
 */
(function () {
  "use strict";

  const PLUGIN_NAME = "hermes-hq-gbrain";
  const API = "/api/plugins/hermes-hq-gbrain";
  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;

  const React = SDK.React;
  const h = React.createElement;
  const HOOKS = SDK.hooks || {};
  const useState = HOOKS.useState || React.useState;
  const useEffect = HOOKS.useEffect || React.useEffect;
  const useCallback = HOOKS.useCallback || React.useCallback;

  const TABS = [
    ["search", "Search"],
    ["pages", "Pages"],
    ["facts", "Facts"],
    ["setup", "Setup"],
  ];

  function apiFetch(path, options) {
    if (!options) return SDK.fetchJSON(API + path);
    return SDK.fetchJSON(API + path, options);
  }

  function BrainGlyph() {
    return h(
      "svg",
      {
        width: 20,
        height: 20,
        viewBox: "0 0 24 24",
        fill: "none",
        stroke: "currentColor",
        strokeWidth: 1.8,
        strokeLinecap: "round",
        strokeLinejoin: "round",
        "aria-hidden": "true",
      },
      h("path", { d: "M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 2.5 2.5 0 0 1 4.44-5.04Z" }),
      h("path", { d: "M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 2.5 2.5 0 0 0-4.44-5.04Z" })
    );
  }

  function totalPageCount(stats) {
    if (!stats || typeof stats !== "object") return null;
    if (typeof stats.total_pages === "number") return stats.total_pages;
    if (typeof stats.pages === "number") return stats.pages;
    if (typeof stats.distinct_slugs === "number") return stats.distinct_slugs;
    if (Array.isArray(stats.groups)) {
      return stats.groups.reduce(function (sum, g) {
        return sum + (typeof g.count === "number" ? g.count : 0);
      }, 0);
    }
    return null;
  }

  function statusSummary(status) {
    if (!status) return "Checking local GBrain…";
    if (!status.installed) return "GBrain CLI not found on this host";
    if (!status.ready) return status.error || "Installed · database needs setup";
    const parts = ["Ready"];
    const pages = totalPageCount(status.stats);
    if (pages !== null) parts.push(pages + (pages === 1 ? " page" : " pages"));
    if (status.cli_version) parts.push(status.cli_version);
    return parts.join(" · ");
  }

  function SettingSwitch(props) {
    return h(
      "div",
      { className: "hq-gb-setting-row" },
      h(
        "div",
        { className: "hq-gb-setting-copy" },
        h("div", { className: "hq-gb-setting-label" }, props.label),
        props.description ? h("div", { className: "hq-gb-setting-desc" }, props.description) : null
      ),
      h("button", {
        type: "button",
        role: "switch",
        "aria-checked": props.checked ? "true" : "false",
        "aria-label": props.label,
        disabled: !!props.busy,
        className: "hq-gb-switch" + (props.checked ? " is-on" : ""),
        onClick: function () {
          props.onChange(!props.checked);
        },
      })
    );
  }

  function PageReaderSheet(props) {
    const page = props.page;
    const loading = props.loading;
    return h(
      "div",
      {
        className: "hq-gb-sheet-backdrop hq-gb-scope",
        onClick: function (e) {
          if (e.target === e.currentTarget) props.onClose();
        },
      },
      h(
        "div",
        { className: "hq-gb-sheet", role: "dialog", "aria-label": page ? page.title : "Page" },
        h(
          "div",
          { className: "hq-gb-sheet-head" },
          h(
            "div",
            { className: "hq-gb-head-text" },
            h("h2", { className: "hq-gb-title" }, loading ? "Loading page…" : (page && page.title) || "Page"),
            page && page.slug ? h("div", { className: "hq-gb-row-meta" }, page.slug) : null
          ),
          h("button", { type: "button", className: "hq-gb-btn", onClick: props.onClose }, "Close")
        ),
        props.error ? h("div", { className: "hq-gb-notice is-error" }, props.error) : null,
        !loading && page
          ? h(
              React.Fragment,
              null,
              page.tags && page.tags.length
                ? h(
                    "div",
                    { className: "hq-gb-chips" },
                    page.type ? h("span", { className: "hq-gb-badge" }, page.type) : null,
                    page.tags.map(function (t) {
                      return h("span", { key: t, className: "hq-gb-badge" }, "#" + t);
                    })
                  )
                : page.type
                ? h("div", { className: "hq-gb-chips" }, h("span", { className: "hq-gb-badge" }, page.type))
                : null,
              h("div", { className: "hq-gb-section-title" }, "Compiled Truth"),
              h("pre", { className: "hq-gb-pre" }, page.compiled_truth || page.content || "Empty page."),
              page.timeline && page.timeline.length
                ? h(
                    React.Fragment,
                    null,
                    h("div", { className: "hq-gb-section-title" }, "Timeline"),
                    h(
                      "div",
                      { className: "hq-gb-list" },
                      page.timeline.map(function (item, idx) {
                        return h(
                          "div",
                          { key: idx, className: "hq-gb-card" },
                          item.date ? h("div", { className: "hq-gb-row-meta" }, item.date) : null,
                          h("div", { className: "hq-gb-row-snippet" }, item.text)
                        );
                      })
                    )
                  )
                : page.timeline_markdown
                ? h(
                    React.Fragment,
                    null,
                    h("div", { className: "hq-gb-section-title" }, "Timeline"),
                    h("pre", { className: "hq-gb-pre" }, page.timeline_markdown)
                  )
                : null,
              page.backlinks && page.backlinks.length
                ? h(
                    React.Fragment,
                    null,
                    h("div", { className: "hq-gb-section-title" }, "Backlinks (" + page.backlinks.length + ")"),
                    h(
                      "div",
                      { className: "hq-gb-chips" },
                      page.backlinks.map(function (bl) {
                        return h(
                          "button",
                          {
                            key: bl.slug + ":" + bl.link_type,
                            type: "button",
                            className: "hq-gb-chip",
                            onClick: function () {
                              props.onOpenSlug(bl.slug);
                            },
                          },
                          bl.title || bl.slug
                        );
                      })
                    )
                  )
                : null,
              page.neighbors && page.neighbors.length
                ? h(
                    React.Fragment,
                    null,
                    h("div", { className: "hq-gb-section-title" }, "Connected Pages"),
                    h(
                      "div",
                      { className: "hq-gb-chips" },
                      page.neighbors.map(function (nb) {
                        return h(
                          "button",
                          {
                            key: nb.slug,
                            type: "button",
                            className: "hq-gb-chip",
                            onClick: function () {
                              props.onOpenSlug(nb.slug);
                            },
                          },
                          nb.title || nb.slug
                        );
                      })
                    )
                  )
                : null
            )
          : null
      )
    );
  }

  function RememberSheet(props) {
    const _fact = useState("");
    const fact = _fact[0];
    const setFact = _fact[1];
    const _entity = useState("");
    const entity = _entity[0];
    const setEntity = _entity[1];
    const _busy = useState(false);
    const busy = _busy[0];
    const setBusy = _busy[1];
    const _err = useState("");
    const err = _err[0];
    const setErr = _err[1];

    function submit(e) {
      if (e && e.preventDefault) e.preventDefault();
      if (!fact.trim() || busy) return;
      setBusy(true);
      setErr("");
      apiFetch("/facts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ fact: fact.trim(), entity: entity.trim(), provenance: "Hermes HQ" }),
      })
        .then(function () {
          setBusy(false);
          props.onSaved();
        })
        .catch(function (error) {
          setBusy(false);
          setErr((error && error.message) || "Could not save fact.");
        });
    }

    return h(
      "div",
      {
        className: "hq-gb-sheet-backdrop hq-gb-scope",
        onClick: function (e) {
          if (e.target === e.currentTarget && !busy) props.onClose();
        },
      },
      h(
        "form",
        { className: "hq-gb-sheet", onSubmit: submit, role: "dialog", "aria-label": "Remember a Fact" },
        h(
          "div",
          { className: "hq-gb-sheet-head" },
          h("h2", { className: "hq-gb-title" }, "Remember a Fact"),
          h("button", { type: "button", className: "hq-gb-btn", disabled: busy, onClick: props.onClose }, "Cancel")
        ),
        err ? h("div", { className: "hq-gb-notice is-error" }, err) : null,
        h("textarea", {
          className: "hq-gb-textarea",
          placeholder: "Something durable you want your brain to remember…",
          value: fact,
          onChange: function (e) {
            setFact(e.target.value);
          },
        }),
        h("input", {
          className: "hq-gb-input",
          type: "text",
          placeholder: "Entity (optional, e.g. user, people/alice-example)",
          value: entity,
          onChange: function (e) {
            setEntity(e.target.value);
          },
        }),
        h(
          "div",
          { className: "hq-gb-search-bar" },
          h(
            "button",
            { type: "submit", className: "hq-gb-btn is-primary", disabled: busy || !fact.trim() },
            busy ? "Saving…" : "Save to GBrain"
          )
        )
      )
    );
  }

  function GBrainPage() {
    const _status = useState(null);
    const status = _status[0];
    const setStatus = _status[1];
    const _loadErr = useState("");
    const loadErr = _loadErr[0];
    const setLoadErr = _loadErr[1];
    const _tab = useState("search");
    const tab = _tab[0];
    const setTab = _tab[1];

    // Search state
    const _query = useState("");
    const query = _query[0];
    const setQuery = _query[1];
    const _mode = useState("hybrid");
    const mode = _mode[0];
    const setMode = _mode[1];
    const _searchBusy = useState(false);
    const searchBusy = _searchBusy[0];
    const setSearchBusy = _searchBusy[1];
    const _searchData = useState(null);
    const searchData = _searchData[0];
    const setSearchData = _searchData[1];

    // Pages state
    const _pageFilter = useState("");
    const pageFilter = _pageFilter[0];
    const setPageFilter = _pageFilter[1];
    const _pageType = useState("");
    const pageType = _pageType[0];
    const setPageType = _pageType[1];
    const _pages = useState([]);
    const pages = _pages[0];
    const setPages = _pages[1];
    const _pagesBusy = useState(false);
    const pagesBusy = _pagesBusy[0];
    const setPagesBusy = _pagesBusy[1];
    const _pagesErr = useState("");
    const pagesErr = _pagesErr[0];
    const setPagesErr = _pagesErr[1];

    // Facts state
    const _factQuery = useState("");
    const factQuery = _factQuery[0];
    const setFactQuery = _factQuery[1];
    const _facts = useState([]);
    const facts = _facts[0];
    const setFacts = _facts[1];
    const _factsBusy = useState(false);
    const factsBusy = _factsBusy[0];
    const setFactsBusy = _factsBusy[1];
    const _rememberOpen = useState(false);
    const rememberOpen = _rememberOpen[0];
    const setRememberOpen = _rememberOpen[1];

    // Reader state
    const _reader = useState(null);
    const reader = _reader[0];
    const setReader = _reader[1];

    // Actions & settings feedback
    const _notice = useState(null);
    const notice = _notice[0];
    const setNotice = _notice[1];
    const _busyKey = useState("");
    const busyKey = _busyKey[0];
    const setBusyKey = _busyKey[1];
    const _doctor = useState(null);
    const doctor = _doctor[0];
    const setDoctor = _doctor[1];

    const loadStatus = useCallback(function () {
      setLoadErr("");
      return apiFetch("/status")
        .then(function (data) {
          setStatus(data);
          if (data && !data.installed) setTab("setup");
        })
        .catch(function (err) {
          setLoadErr((err && err.message) || "Could not reach the GBrain plugin.");
        });
    }, []);

    const loadPages = useCallback(function (opts) {
      const q = opts && opts.q !== undefined ? opts.q : pageFilter;
      const t = opts && opts.type !== undefined ? opts.type : pageType;
      setPagesBusy(true);
      setPagesErr("");
      const params = new URLSearchParams();
      if (q.trim()) params.set("q", q.trim());
      if (t.trim()) params.set("type", t.trim());
      params.set("limit", "50");
      apiFetch("/pages?" + params.toString())
        .then(function (data) {
          setPagesBusy(false);
          if (data && data.ok === false) {
            setPagesErr(data.error || "Could not load pages.");
            setPages([]);
          } else {
            setPages((data && data.pages) || []);
          }
        })
        .catch(function (err) {
          setPagesBusy(false);
          setPagesErr((err && err.message) || "Could not load pages.");
        });
    }, [pageFilter, pageType]);

    const loadFacts = useCallback(function (qText) {
      const q = qText !== undefined ? qText : factQuery;
      setFactsBusy(true);
      const params = new URLSearchParams();
      if (q.trim()) params.set("q", q.trim());
      params.set("limit", "25");
      apiFetch("/facts?" + params.toString())
        .then(function (data) {
          setFactsBusy(false);
          setFacts((data && data.facts) || []);
        })
        .catch(function () {
          setFactsBusy(false);
        });
    }, [factQuery]);

    useEffect(function () {
      loadStatus();
    }, [loadStatus]);

    useEffect(function () {
      if (!status || !status.installed) return;
      if (tab === "pages") loadPages({});
      if (tab === "facts") loadFacts();
    }, [tab, status && status.installed]);

    function runSearch(e) {
      if (e && e.preventDefault) e.preventDefault();
      if (!query.trim()) return;
      setSearchBusy(true);
      const params = new URLSearchParams({ q: query.trim(), mode: mode, limit: "12" });
      apiFetch("/search?" + params.toString())
        .then(function (data) {
          setSearchBusy(false);
          setSearchData(data);
        })
        .catch(function (err) {
          setSearchBusy(false);
          setSearchData({ ok: false, error: (err && err.message) || "Search failed.", results: [], facts: [] });
        });
    }

    function openSlug(slug) {
      if (!slug) return;
      setReader({ loading: true, page: null, error: "" });
      apiFetch("/pages/" + encodeURI(slug))
        .then(function (data) {
          setReader({ loading: false, page: data, error: "" });
        })
        .catch(function (err) {
          setReader({ loading: false, page: { slug: slug, title: slug }, error: (err && err.message) || "Could not open page." });
        });
    }

    function updateSetting(key, value) {
      if (!status) return;
      const prev = status.settings || {};
      setBusyKey(key);
      setNotice(null);
      setStatus(Object.assign({}, status, { settings: Object.assign({}, prev, { [key]: value }) }));
      apiFetch("/settings", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [key]: value }),
      })
        .then(function (next) {
          setBusyKey("");
          setStatus(next);
          setNotice({ text: "Saved.", isError: false });
        })
        .catch(function (err) {
          setBusyKey("");
          setStatus(Object.assign({}, status, { settings: prev }));
          setNotice({ text: (err && err.message) || "Could not save setting.", isError: true });
        });
    }

    function runSync() {
      setBusyKey("sync");
      setNotice(null);
      apiFetch("/sync", { method: "POST" })
        .then(function () {
          setBusyKey("");
          setNotice({ text: "Brain sync finished.", isError: false });
          loadStatus();
        })
        .catch(function (err) {
          setBusyKey("");
          setNotice({ text: (err && err.message) || "Sync failed.", isError: true });
        });
    }

    function runDoctor() {
      setBusyKey("doctor");
      setNotice(null);
      apiFetch("/doctor")
        .then(function (data) {
          setBusyKey("");
          setDoctor(data);
        })
        .catch(function (err) {
          setBusyKey("");
          setNotice({ text: (err && err.message) || "Health check failed.", isError: true });
        });
    }

    const tileClass =
      "hq-gb-tile" + (status && status.ready ? " is-ready" : status && !status.ready ? " is-warn" : "");

    const settings = (status && status.settings) || {};

    return h(
      "div",
      { className: "hq-gb-root" },
      h(
        "div",
        { className: "hq-gb-page" },
        // Header
        h(
          "div",
          { className: "hq-gb-header" },
          h(
            "div",
            { className: "hq-gb-head-left" },
            h("div", { className: tileClass }, h(BrainGlyph)),
            h(
              "div",
              { className: "hq-gb-head-text" },
              h(
                "div",
                { className: "hq-gb-title-row" },
                h("h1", { className: "hq-gb-title" }, "GBrain"),
                h("span", { className: "hq-gb-badge" }, "Beta")
              ),
              h("div", { className: "hq-gb-sub" }, statusSummary(status))
            )
          ),
          status && status.installed
            ? h(
                "button",
                {
                  type: "button",
                  className: "hq-gb-btn",
                  disabled: busyKey === "sync",
                  onClick: runSync,
                },
                busyKey === "sync" ? "Syncing…" : "Sync Now"
              )
            : h(
                "button",
                { type: "button", className: "hq-gb-btn", onClick: loadStatus },
                "Re-check"
              )
        ),

        loadErr ? h("div", { className: "hq-gb-notice is-error" }, loadErr) : null,
        notice ? h("div", { className: "hq-gb-notice" + (notice.isError ? " is-error" : "") }, notice.text) : null,

        // Tabs
        h(
          "div",
          { className: "hq-gb-tabs", role: "tablist" },
          TABS.map(function (entry) {
            const id = entry[0];
            const label = entry[1];
            const active = tab === id;
            return h(
              "button",
              {
                key: id,
                type: "button",
                role: "tab",
                "aria-selected": active ? "true" : "false",
                className: "hq-gb-tab" + (active ? " is-active" : ""),
                onClick: function () {
                  setTab(id);
                },
              },
              label
            );
          })
        ),

        // SEARCH TAB
        tab === "search"
          ? h(
              React.Fragment,
              null,
              h(
                "form",
                { className: "hq-gb-card", onSubmit: runSearch },
                h(
                  "div",
                  { className: "hq-gb-search-bar" },
                  h("input", {
                    className: "hq-gb-input",
                    type: "search",
                    placeholder: "Search people, companies, notes, decisions…",
                    value: query,
                    onChange: function (e) {
                      setQuery(e.target.value);
                    },
                  }),
                  h(
                    "button",
                    { type: "submit", className: "hq-gb-btn is-primary", disabled: searchBusy || !query.trim() },
                    searchBusy ? "Searching…" : "Search"
                  )
                ),
                h(
                  "div",
                  { className: "hq-gb-chips" },
                  ["hybrid", "keyword"].map(function (m) {
                    return h(
                      "button",
                      {
                        key: m,
                        type: "button",
                        className: "hq-gb-chip" + (mode === m ? " is-active" : ""),
                        onClick: function () {
                          setMode(m);
                        },
                      },
                      m === "hybrid" ? "Hybrid Search" : "Exact Keyword"
                    );
                  })
                )
              ),
              searchData && searchData.error
                ? h("div", { className: "hq-gb-notice is-error" }, searchData.error)
                : null,
              searchData && searchData.results && searchData.results.length
                ? h(
                    "div",
                    { className: "hq-gb-list" },
                    h("div", { className: "hq-gb-section-title" }, "Pages (" + searchData.results.length + ")"),
                    searchData.results.map(function (r, idx) {
                      return h(
                        "button",
                        {
                          key: (r.slug || "res") + "-" + idx,
                          type: "button",
                          className: "hq-gb-row",
                          onClick: function () {
                            if (r.slug) openSlug(r.slug);
                          },
                        },
                        h(
                          "div",
                          { className: "hq-gb-row-top" },
                          h("div", { className: "hq-gb-row-title" }, r.title || r.slug),
                          r.type ? h("span", { className: "hq-gb-badge" }, r.type) : null
                        ),
                        r.slug ? h("div", { className: "hq-gb-row-meta" }, r.slug) : null,
                        r.snippet ? h("div", { className: "hq-gb-row-snippet" }, r.snippet) : null
                      );
                    })
                  )
                : searchData && !searchData.error
                ? h("div", { className: "hq-gb-empty" }, "No matching pages found.")
                : h("div", { className: "hq-gb-empty" }, "Search your GBrain knowledge graph by concept, person, company, or exact keyword."),
              searchData && searchData.facts && searchData.facts.length
                ? h(
                    "div",
                    { className: "hq-gb-list" },
                    h("div", { className: "hq-gb-section-title" }, "Matching Facts (" + searchData.facts.length + ")"),
                    searchData.facts.map(function (f, idx) {
                      return h(
                        "div",
                        { key: f.id || idx, className: "hq-gb-card" },
                        h("div", { className: "hq-gb-row-title" }, f.fact),
                        f.entity ? h("div", { className: "hq-gb-row-meta" }, f.entity) : null
                      );
                    })
                  )
                : null
            )
          : null,

        // PAGES TAB
        tab === "pages"
          ? h(
              React.Fragment,
              null,
              h(
                "div",
                { className: "hq-gb-card" },
                h(
                  "div",
                  { className: "hq-gb-search-bar" },
                  h("input", {
                    className: "hq-gb-input",
                    type: "search",
                    placeholder: "Filter by name, slug, or prefix…",
                    value: pageFilter,
                    onChange: function (e) {
                      setPageFilter(e.target.value);
                    },
                  }),
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hq-gb-btn",
                      disabled: pagesBusy,
                      onClick: function () {
                        loadPages({ q: pageFilter, type: pageType });
                      },
                    },
                    pagesBusy ? "Loading…" : "Filter"
                  )
                ),
                h(
                  "div",
                  { className: "hq-gb-chips" },
                  [
                    ["", "All"],
                    ["person", "People"],
                    ["company", "Companies"],
                    ["project", "Projects"],
                    ["meeting", "Meetings"],
                  ].map(function (pair) {
                    return h(
                      "button",
                      {
                        key: pair[0] || "all",
                        type: "button",
                        className: "hq-gb-chip" + (pageType === pair[0] ? " is-active" : ""),
                        onClick: function () {
                          setPageType(pair[0]);
                          loadPages({ q: pageFilter, type: pair[0] });
                        },
                      },
                      pair[1]
                    );
                  })
                )
              ),
              pagesErr ? h("div", { className: "hq-gb-notice is-error" }, pagesErr) : null,
              pages.length
                ? h(
                    "div",
                    { className: "hq-gb-list" },
                    pages.map(function (p) {
                      return h(
                        "button",
                        {
                          key: p.slug,
                          type: "button",
                          className: "hq-gb-row",
                          onClick: function () {
                            openSlug(p.slug);
                          },
                        },
                        h(
                          "div",
                          { className: "hq-gb-row-top" },
                          h("div", { className: "hq-gb-row-title" }, p.title || p.slug),
                          p.type ? h("span", { className: "hq-gb-badge" }, p.type) : null
                        ),
                        h("div", { className: "hq-gb-row-meta" }, p.slug)
                      );
                    })
                  )
                : !pagesBusy
                ? h("div", { className: "hq-gb-empty" }, "No pages to show yet.")
                : null
            )
          : null,

        // FACTS TAB
        tab === "facts"
          ? h(
              React.Fragment,
              null,
              h(
                "div",
                { className: "hq-gb-card" },
                h(
                  "div",
                  { className: "hq-gb-search-bar" },
                  h("input", {
                    className: "hq-gb-input",
                    type: "search",
                    placeholder: "Ask a question or filter recalled facts…",
                    value: factQuery,
                    onChange: function (e) {
                      setFactQuery(e.target.value);
                    },
                  }),
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hq-gb-btn",
                      disabled: factsBusy,
                      onClick: function () {
                        loadFacts(factQuery);
                      },
                    },
                    factsBusy ? "Loading…" : "Recall"
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hq-gb-btn is-primary",
                      onClick: function () {
                        setRememberOpen(true);
                      },
                    },
                    "Remember"
                  )
                )
              ),
              facts.length
                ? h(
                    "div",
                    { className: "hq-gb-list" },
                    facts.map(function (f, idx) {
                      return h(
                        "div",
                        { key: f.id || idx, className: "hq-gb-card" },
                        h("div", { className: "hq-gb-row-title" }, f.fact),
                        h(
                          "div",
                          { className: "hq-gb-chips" },
                          f.entity ? h("span", { className: "hq-gb-badge" }, f.entity) : null,
                          f.kind ? h("span", { className: "hq-gb-badge" }, f.kind) : null,
                          f.provenance ? h("span", { className: "hq-gb-badge" }, f.provenance) : null
                        )
                      );
                    })
                  )
                : !factsBusy
                ? h("div", { className: "hq-gb-empty" }, "No saved facts matched. Tap Remember to save one.")
                : null
            )
          : null,

        // SETUP & HEALTH TAB
        tab === "setup"
          ? h(
              React.Fragment,
              null,
              status && !status.installed
                ? h(
                    "div",
                    { className: "hq-gb-card" },
                    h("div", { className: "hq-gb-section-title" }, "Install GBrain on Your Host"),
                    h(
                      "p",
                      { className: "hq-gb-setting-desc" },
                      "GBrain runs locally on the same computer as Hermes. Once installed, tap Re-check above."
                    ),
                    h(
                      "pre",
                      { className: "hq-gb-code" },
                      "bun install -g gbrain\ngbrain init --pglite\ngbrain import ~/notes/"
                    )
                  )
                : h(
                    "div",
                    { className: "hq-gb-card" },
                    h("div", { className: "hq-gb-section-title" }, "Brain Status"),
                    h(
                      "div",
                      { className: "hq-gb-stats-grid" },
                      h(
                        "div",
                        { className: "hq-gb-stat" },
                        h("div", { className: "hq-gb-stat-num" }, status && status.ready ? "Ready" : "Check"),
                        h("div", { className: "hq-gb-stat-label" }, (status && status.cli_version) || "CLI")
                      ),
                      totalPageCount(status && status.stats) !== null
                        ? h(
                            "div",
                            { className: "hq-gb-stat" },
                            h("div", { className: "hq-gb-stat-num" }, String(totalPageCount(status.stats))),
                            h("div", { className: "hq-gb-stat-label" }, "Pages")
                          )
                        : null,
                      status && status.engine && status.engine.engine
                        ? h(
                            "div",
                            { className: "hq-gb-stat" },
                            h("div", { className: "hq-gb-stat-num" }, String(status.engine.engine)),
                            h("div", { className: "hq-gb-stat-label" }, "Engine")
                          )
                        : null
                    ),
                    h(
                      "div",
                      { className: "hq-gb-search-bar" },
                      h(
                        "button",
                        { type: "button", className: "hq-gb-btn", disabled: busyKey === "doctor", onClick: runDoctor },
                        busyKey === "doctor" ? "Checking…" : "Run Health Check"
                      ),
                      h(
                        "button",
                        { type: "button", className: "hq-gb-btn", disabled: busyKey === "sync", onClick: runSync },
                        busyKey === "sync" ? "Syncing…" : "Sync Now"
                      )
                    ),
                    doctor
                      ? h(
                          "div",
                          { className: "hq-gb-setting-desc" },
                          "Health score: " +
                            (doctor.score !== null && doctor.score !== undefined ? doctor.score : "n/a") +
                            " (" +
                            ((doctor.checks && doctor.checks.length) || 0) +
                            " checks)"
                        )
                      : null
                  ),
              h(
                "div",
                { className: "hq-gb-card" },
                h("div", { className: "hq-gb-section-title" }, "Bot Access"),
                h(SettingSwitch, {
                  label: "Enable GBrain Tools",
                  description: "Gives this bot read-only search, page lookup, and fact recall tools.",
                  checked: settings.enabled !== false,
                  busy: busyKey === "enabled",
                  onChange: function (next) {
                    updateSetting("enabled", next);
                  },
                }),
                h(SettingSwitch, {
                  label: "Allow Bots to Write",
                  description: "Off by default. Lets this bot save new facts and update pages in GBrain.",
                  checked: !!settings.allow_writes,
                  busy: busyKey === "allow_writes",
                  onChange: function (next) {
                    updateSetting("allow_writes", next);
                  },
                }),
                h(SettingSwitch, {
                  label: "Auto-Recall in 1:1 Chats",
                  description: "Off by default. Quietly pulls relevant GBrain facts into your private 1:1 chats.",
                  checked: !!settings.auto_recall,
                  busy: busyKey === "auto_recall",
                  onChange: function (next) {
                    updateSetting("auto_recall", next);
                  },
                })
              ),
              h(
                "div",
                { className: "hq-gb-card" },
                h("div", { className: "hq-gb-section-title" }, "Works with Proactivity"),
                h(
                  "p",
                  { className: "hq-gb-setting-desc" },
                  "Turn on GBrain under Settings › Proactivity (Beta) › What It May Read to let check-ins pull read-only background context on people, companies, and projects."
                )
              )
            )
          : null
      ),
      reader
        ? h(PageReaderSheet, {
            page: reader.page,
            loading: reader.loading,
            error: reader.error,
            onClose: function () {
              setReader(null);
            },
            onOpenSlug: openSlug,
          })
        : null,
      rememberOpen
        ? h(RememberSheet, {
            onClose: function () {
              setRememberOpen(false);
            },
            onSaved: function () {
              setRememberOpen(false);
              setNotice({ text: "Saved to GBrain.", isError: false });
              loadFacts(factQuery);
            },
          })
        : null
    );
  }

  window.__HERMES_PLUGINS__.register(PLUGIN_NAME, GBrainPage);
})();
