/* AgentBoard — the bundled application (docs/plans/ledger-and-agentboard.md
 * §7). Every Agent's work in one place: the account's Ledger, one card per
 * session, in lanes by state. Addressed by the hash so a conversation can link
 * straight to a view of it (octopus.json):
 *
 *   #/                    the board: Needs you, Working, Recent (idle, last
 *                         7 days), Archived (folded); filter by agent, hide
 *                         schedule fires and delegations, search
 *   #/agent/<id>          the board, narrowed to one agent
 *   #/item/<session_id>   one piece of work: summary, last prompt, files
 *                         touched, counts and its timeline
 *
 * It stores nothing. It reads /api/v1/ledger and /api/v1/agents with the token
 * it was opened with (the `octopus_app_token` cookie the Octopus page sets on
 * /apps), sent as a bearer header — never in a URL. While visible it asks every
 * five seconds for what changed (`changed_since`), and stops when hidden.
 * Everything a session said is put in the page as text, never as markup.
 */
(function () {
  "use strict";

  var root = document.getElementById("root");
  var framed = window.parent !== window;

  var POLL_MS = 5000;
  // A full reload now and then: what changed_since cannot say — a deleted
  // session, an item ageing out of Recent.
  var RELOAD_MS = 60000;
  var RECENT_DAYS = 7;
  var PAGE = 200;
  var HIDE_KEY = "octopus.agentboard.hide";

  var LANES = [
    { key: "needs_you", title: "Needs you", empty: "Nothing is waiting on you." },
    { key: "working", title: "Working", empty: "Nothing is running." },
    { key: "idle", title: "Recent", empty: "Nothing in the last 7 days." },
    { key: "archived", title: "Archived", empty: "Nothing archived.", folded: true },
  ];
  var STATE_LABEL = {
    working: "Working",
    needs_you: "Needs you",
    idle: "Idle",
    archived: "Archived",
  };
  var ORIGINS = ["user", "schedule", "delegation", "fork", "application", "app", "channel"];
  var ORIGIN_LABEL = {
    user: "",
    schedule: "Schedule",
    delegation: "Delegated",
    fork: "Fork",
    application: "App build",
    app: "From an app",
    channel: "From a Channel",
  };
  var EVENT_LABEL = {
    turn_started: "Asked",
    turn_ended: "Answered",
    turn_failed: "Failed",
    turn_interrupted: "Interrupted",
    question: "Asked you",
    bg_started: "Started in the background",
    bg_completed: "Background task ended",
    delegated: "Delegated",
    archived: "Archived",
    unarchived: "Restored",
    renamed: "Renamed",
    backfilled: "Recorded",
  };

  var state = {
    agents: {},
    agentList: [],
    items: {},
    asOf: null,
    agent: "",
    q: "",
    hide: readHide(),
    showArchived: false,
    error: null,
    loaded: false,
    route: null,
    pollTimer: null,
    reloadTimer: null,
    lastSync: null,
    epoch: 0,
  };

  // --------------------------------------------------------------- plumbing

  function token() {
    var m = document.cookie.match(/(?:^|;\s*)octopus_app_token=([^;]*)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  function json(path, params) {
    var qs = [];
    Object.keys(params || {}).forEach(function (k) {
      var v = params[k];
      if (v === null || v === undefined || v === "" || v === false) return;
      (Array.isArray(v) ? v : [v]).forEach(function (one) {
        qs.push(encodeURIComponent(k) + "=" + encodeURIComponent(String(one)));
      });
    });
    var url = location.origin + path + (qs.length ? "?" + qs.join("&") : "");
    return fetch(url, {
      headers: { Authorization: "Bearer " + token() },
      cache: "no-store",
    }).then(function (res) {
      if (!res.ok) {
        return res
          .json()
          .catch(function () {
            return {};
          })
          .then(function (body) {
            var err = new Error(
              (body && typeof body.detail === "string" && body.detail) || "HTTP " + res.status
            );
            err.status = res.status;
            throw err;
          });
      }
      return res.json();
    });
  }

  function readHide() {
    try {
      var v = JSON.parse(localStorage.getItem(HIDE_KEY) || "null");
      if (v && typeof v === "object") return { schedule: !!v.schedule, delegation: !!v.delegation };
    } catch (e) {
      /* a corrupt value is the default */
    }
    return { schedule: false, delegation: false };
  }

  function saveHide() {
    try {
      localStorage.setItem(HIDE_KEY, JSON.stringify(state.hide));
    } catch (e) {
      /* private mode: the choice lasts the page */
    }
  }

  /** Tell Octopus where this frame is, so its Back and Copy link work. */
  function report(target, title) {
    if (framed) {
      window.parent.postMessage(
        { type: "octopus:v1:location", target: target, title: title || null },
        location.origin
      );
    }
  }

  /** Ask Octopus to go to a session. It does so only for a session this
   * account can read; outside Octopus's frame there is nobody to ask, so the
   * button is not drawn there. */
  function openSession(sessionId) {
    window.parent.postMessage({ type: "octopus:v1:session", session_id: sessionId }, location.origin);
  }

  /** An element, with strings as text — never as markup. */
  function h(tag, attrs, children) {
    var el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "class") el.className = v;
        else if (k === "text") el.textContent = v;
        else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), v);
        else el.setAttribute(k, v === true ? "" : v);
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined || c === false) return;
      el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return el;
  }

  function ago(iso) {
    if (!iso) return "";
    var t = Date.parse(iso);
    if (isNaN(t)) return "";
    var s = Math.max(0, Math.round((Date.now() - t) / 1000));
    if (s < 45) return "just now";
    var m = Math.round(s / 60);
    if (m < 60) return m + "m ago";
    var hr = Math.round(m / 60);
    if (hr < 24) return hr + "h ago";
    var d = Math.round(hr / 24);
    if (d < 30) return d + "d ago";
    return new Date(t).toLocaleDateString();
  }

  function when(iso) {
    var t = Date.parse(iso || "");
    return isNaN(t) ? "" : new Date(t).toLocaleString();
  }

  function avatar(name, glyph, small) {
    var cls = "avatar" + (small ? " small" : "");
    var g = (glyph || "").trim();
    if (/^(https?:|data:image\/)/i.test(g)) {
      return h("span", { class: cls }, [h("img", { src: g, alt: "" })]);
    }
    return h("span", { class: cls, "aria-hidden": "true", text: g || (name || "?").charAt(0).toUpperCase() });
  }

  // ------------------------------------------------------------------ data

  function filterParams() {
    var origins = null;
    if (state.hide.schedule || state.hide.delegation) {
      origins = ORIGINS.filter(function (o) {
        return !(o === "schedule" && state.hide.schedule) && !(o === "delegation" && state.hide.delegation);
      });
    }
    return { agent: state.agent || null, origin: origins, q: state.q.trim() || null };
  }

  function fetchAll(params) {
    var items = [];
    function page(cursor) {
      return json("/api/v1/ledger", Object.assign({}, params, { limit: PAGE, cursor: cursor })).then(function (p) {
        items = items.concat(p.items);
        if (p.next_cursor && items.length < 1000) return page(p.next_cursor);
        return { items: items, as_of: p.as_of };
      });
    }
    return page(null);
  }

  function loadAgents() {
    return json("/api/v1/agents", { archived: true, limit: 200 }).then(function (p) {
      state.agents = {};
      p.items.forEach(function (a) {
        state.agents[a.id] = a;
      });
      state.agentList = p.items
        .filter(function (a) {
          return !a.archived;
        })
        .sort(function (a, b) {
          return a.name.localeCompare(b.name);
        });
    });
  }

  /** Every item the board can show under the current filters. */
  function reload() {
    var epoch = ++state.epoch;
    var f = filterParams();
    var active = fetchAll(Object.assign({}, f, { active: true }));
    var recent = fetchAll(Object.assign({}, f, { state: "idle", window: RECENT_DAYS + "d" }));
    var archived = state.showArchived
      ? fetchAll(Object.assign({}, f, { state: "archived", window: "30d" }))
      : Promise.resolve({ items: [] });
    return Promise.all([active, recent, archived]).then(function (r) {
      if (epoch !== state.epoch) return;
      var items = {};
      r.forEach(function (one) {
        one.items.forEach(function (it) {
          items[it.session_id] = it;
        });
      });
      state.items = items;
      state.asOf = r[0].as_of;
      state.loaded = true;
      state.error = null;
      state.lastSync = Date.now();
    });
  }

  /** Only what changed since the last answer, kept by session id. */
  function poll() {
    if (!state.asOf) return reload();
    var epoch = state.epoch;
    return fetchAll(Object.assign({}, filterParams(), { changed_since: state.asOf })).then(function (r) {
      if (epoch !== state.epoch) return;
      r.items.forEach(function (it) {
        state.items[it.session_id] = it;
      });
      state.asOf = r.as_of;
      state.error = null;
      state.lastSync = Date.now();
    });
  }

  function failed(e) {
    state.error = e.status === 401 ? "Your sign-in has ended — reload Octopus to sign in again." : e.message;
    render();
  }

  // ----------------------------------------------------------- live updates

  function stopTimers() {
    clearTimeout(state.pollTimer);
    clearTimeout(state.reloadTimer);
    state.pollTimer = state.reloadTimer = null;
  }

  function schedule() {
    stopTimers();
    if (document.visibilityState !== "visible") return;
    state.pollTimer = setTimeout(function () {
      tick(false);
    }, POLL_MS);
    state.reloadTimer = setTimeout(function () {
      tick(true);
    }, RELOAD_MS);
  }

  function tick(full) {
    var r = state.route;
    var work;
    if (r && r.view === "item") work = loadItem(r.id, true);
    else work = (full ? reload() : poll()).then(render);
    work.catch(failed).then(schedule);
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") tick(false);
    else stopTimers();
  });

  // ---------------------------------------------------------------- routing

  function parse() {
    var hash = location.hash.replace(/^#\/?/, "");
    var parts = hash.split("/").map(function (p) {
      try {
        return decodeURIComponent(p);
      } catch (e) {
        return p;
      }
    });
    if (parts[0] === "item" && parts[1]) return { view: "item", id: parts[1] };
    if (parts[0] === "agent" && parts[1]) return { view: "board", agent: parts[1] };
    return { view: "board", agent: "" };
  }

  function go(hash) {
    if (location.hash === hash) route();
    else location.hash = hash;
  }

  function route() {
    var r = parse();
    state.route = r;
    stopTimers();
    if (r.view === "item") {
      root.replaceChildren(h("p", { class: "loading", text: "Loading…" }));
      loadItem(r.id, false).catch(failedItem).then(schedule);
      return;
    }
    if (r.agent !== state.agent) {
      state.agent = r.agent;
    }
    render();
    reload().then(render).catch(failed).then(schedule);
    var a = state.agents[r.agent];
    report(r.agent ? "#/agent/" + encodeURIComponent(r.agent) : "#/", a ? a.name + " — AgentBoard" : "AgentBoard");
  }

  window.addEventListener("hashchange", route);

  // ------------------------------------------------------------------ board

  function laneOf(it) {
    if (it.state === "idle") {
      var t = Date.parse(it.last_activity_at);
      if (isNaN(t) || Date.now() - t > RECENT_DAYS * 86400000) return null;
    }
    return it.state;
  }

  function card(it) {
    var agentName = it.agent_name || (state.agents[it.agent_id] || {}).name || "No agent";
    var badges = [];
    if (ORIGIN_LABEL[it.origin]) badges.push(h("span", { class: "badge origin", text: ORIGIN_LABEL[it.origin] }));
    if (it.bg_running > 0)
      badges.push(h("span", { class: "badge bg", text: it.bg_running + " in background" }));
    if (it.errors > 0) badges.push(h("span", { class: "badge err", text: it.errors + (it.errors === 1 ? " error" : " errors") }));
    var body = it.summary || it.last_prompt;
    return h(
      "a",
      {
        class: "card state-" + it.state,
        href: "#/item/" + encodeURIComponent(it.session_id),
        "data-session": it.session_id,
      },
      [
        h("div", { class: "card-head" }, [
          avatar(agentName, it.agent_avatar, true),
          h("span", { class: "card-agent", text: agentName }),
          h("span", { class: "card-time", title: when(it.last_activity_at), text: ago(it.last_activity_at) }),
        ]),
        h("div", { class: "card-title", text: it.title || "Untitled session" }),
        body ? h("div", { class: "card-summary", text: body }) : null,
        badges.length ? h("div", { class: "card-badges" }, badges) : null,
      ]
    );
  }

  function toolbar() {
    var agentSel = h(
      "select",
      {
        class: "filter-agent",
        "aria-label": "Agent",
        onchange: function (e) {
          go(e.target.value ? "#/agent/" + encodeURIComponent(e.target.value) : "#/");
        },
      },
      [h("option", { value: "", text: "All agents" })].concat(
        state.agentList.map(function (a) {
          return h("option", { value: a.id, text: a.name, selected: a.id === state.agent });
        })
      )
    );
    if (state.agent && !state.agents[state.agent]) {
      agentSel.appendChild(h("option", { value: state.agent, text: "(unknown agent)", selected: true }));
    }
    var search = h("input", {
      class: "filter-q",
      type: "search",
      placeholder: "Search titles, summaries, prompts",
      "aria-label": "Search",
      value: state.q,
    });
    var debounce = null;
    search.addEventListener("input", function () {
      clearTimeout(debounce);
      debounce = setTimeout(function () {
        state.q = search.value;
        reload().then(renderLanes).catch(failed);
      }, 250);
    });
    function hideBox(key, label) {
      return h("label", { class: "toggle" }, [
        h("input", {
          type: "checkbox",
          class: "hide-" + key,
          checked: state.hide[key],
          onchange: function (e) {
            state.hide[key] = e.target.checked;
            saveHide();
            reload().then(renderLanes).catch(failed);
          },
        }),
        label,
      ]);
    }
    return h("div", { class: "toolbar" }, [
      agentSel,
      search,
      hideBox("schedule", "Hide schedule fires"),
      hideBox("delegation", "Hide delegations"),
    ]);
  }

  var lanesEl = null;
  var statusEl = null;

  function render() {
    if (state.route && state.route.view === "item") return;
    lanesEl = h("div", { class: "lanes" });
    statusEl = h("span", { class: "sync muted" });
    root.replaceChildren(
      h("div", { class: "page" }, [
        h("header", { class: "top" }, [
          h("h1", { text: "AgentBoard" }),
          h("span", { class: "subtitle muted", text: "Every Agent's work, as it happens" }),
          statusEl,
        ]),
        toolbar(),
        lanesEl,
      ])
    );
    renderLanes();
  }

  function renderLanes() {
    if (!lanesEl) return;
    if (statusEl) {
      statusEl.textContent = state.error ? "" : state.lastSync ? "Live" : "";
      statusEl.className = "sync" + (state.lastSync && !state.error ? " live" : " muted");
    }
    if (state.error) {
      lanesEl.replaceChildren(h("p", { class: "error", text: state.error }));
      return;
    }
    if (!state.loaded) {
      lanesEl.replaceChildren(h("p", { class: "loading", text: "Loading…" }));
      return;
    }
    var byLane = { needs_you: [], working: [], idle: [], archived: [] };
    Object.keys(state.items).forEach(function (sid) {
      var it = state.items[sid];
      var lane = laneOf(it);
      if (lane && byLane[lane]) byLane[lane].push(it);
    });
    Object.keys(byLane).forEach(function (k) {
      byLane[k].sort(function (a, b) {
        return a.last_activity_at < b.last_activity_at ? 1 : a.last_activity_at > b.last_activity_at ? -1 : 0;
      });
    });
    lanesEl.replaceChildren.apply(
      lanesEl,
      LANES.map(function (lane) {
        var list = byLane[lane.key];
        var folded = lane.folded && !state.showArchived;
        var head = h("div", { class: "lane-head" }, [
          h("h2", { text: lane.title }),
          folded ? null : h("span", { class: "count", text: String(list.length) }),
          lane.folded
            ? h("button", {
                class: "fold",
                type: "button",
                "aria-expanded": String(!folded),
                text: folded ? "Show" : "Hide",
                onclick: function () {
                  state.showArchived = !state.showArchived;
                  if (state.showArchived) reload().then(renderLanes).catch(failed);
                  else renderLanes();
                },
              })
            : null,
        ]);
        return h("section", { class: "lane lane-" + lane.key + (folded ? " folded" : ""), "data-lane": lane.key }, [
          head,
          folded
            ? null
            : h(
                "div",
                { class: "lane-cards" },
                list.length ? list.map(card) : [h("p", { class: "empty muted", text: lane.empty })]
              ),
        ]);
      })
    );
  }

  // ------------------------------------------------------------------- item

  var itemEvents = { id: null, items: [], cursor: null };

  function failedItem(e) {
    var msg =
      e.status === 404
        ? "This work is not on the board — it may have been deleted, or belong to an agent you cannot see."
        : e.status === 401
          ? "Your sign-in has ended — reload Octopus to sign in again."
          : e.message;
    root.replaceChildren(
      h("div", { class: "page" }, [
        h("a", { class: "back", href: "#/", text: "← AgentBoard" }),
        h("p", { class: "error", text: msg }),
      ])
    );
  }

  function loadItem(id, refresh) {
    var fresh = itemEvents.id !== id;
    var events = json("/api/v1/ledger/" + encodeURIComponent(id) + "/events", { limit: 50 });
    return Promise.all([json("/api/v1/ledger/" + encodeURIComponent(id)), events]).then(function (r) {
      if (!state.route || state.route.view !== "item" || state.route.id !== id) return;
      var newest = r[1].items;
      if (fresh || !refresh) {
        itemEvents = { id: id, items: newest, cursor: r[1].next_cursor };
      } else {
        // Keep the older pages already loaded; put what is new on top.
        var seen = {};
        itemEvents.items.forEach(function (e) {
          seen[e.id] = true;
        });
        itemEvents.items = newest
          .filter(function (e) {
            return !seen[e.id];
          })
          .concat(itemEvents.items);
      }
      renderItem(r[0]);
      if (!refresh) report("#/item/" + encodeURIComponent(id), (r[0].title || "Work") + " — AgentBoard");
    });
  }

  function moreEvents(id, button) {
    button.disabled = true;
    json("/api/v1/ledger/" + encodeURIComponent(id) + "/events", { limit: 50, cursor: itemEvents.cursor })
      .then(function (p) {
        itemEvents.items = itemEvents.items.concat(p.items);
        itemEvents.cursor = p.next_cursor;
        var list = document.querySelector(".timeline");
        if (list) list.replaceWith(timeline(id));
      })
      .catch(function (e) {
        button.disabled = false;
        button.textContent = "Could not load: " + e.message;
      });
  }

  function timeline(id) {
    var rows = itemEvents.items.map(function (e) {
      return h("li", { class: "event kind-" + e.kind }, [
        h("span", { class: "event-when", title: when(e.at), text: ago(e.at) }),
        h("span", { class: "event-kind", text: EVENT_LABEL[e.kind] || e.kind }),
        e.text ? h("span", { class: "event-text", text: e.text }) : null,
      ]);
    });
    var wrap = h("div", { class: "timeline" }, [
      rows.length ? h("ol", null, rows) : h("p", { class: "muted", text: "Nothing recorded yet." }),
    ]);
    if (itemEvents.cursor) {
      var btn = h("button", {
        class: "more",
        type: "button",
        text: "Older events",
        onclick: function () {
          moreEvents(id, btn);
        },
      });
      wrap.appendChild(btn);
    }
    return wrap;
  }

  function field(label, value, cls) {
    return h("section", { class: "field " + (cls || "") }, [
      h("h3", { text: label }),
      value ? h("p", { class: "field-text", text: value }) : h("p", { class: "muted", text: "—" }),
    ]);
  }

  function renderItem(it) {
    var agentName = it.agent_name || (state.agents[it.agent_id] || {}).name || "No agent";
    var counts = [
      it.turns + (it.turns === 1 ? " turn" : " turns"),
      it.errors + (it.errors === 1 ? " error" : " errors"),
      it.files_touched.length + (it.files_touched.length === 1 ? " file" : " files"),
    ];
    if (it.bg_running > 0) counts.push(it.bg_running + " in background");
    var files = it.files_touched.slice().reverse();
    root.replaceChildren(
      h("div", { class: "page item-page" }, [
        h("div", { class: "item-nav" }, [
          h("a", {
            class: "back",
            href: it.agent_id && state.agent === it.agent_id ? "#/agent/" + encodeURIComponent(it.agent_id) : "#/",
            text: "← AgentBoard",
          }),
          framed
            ? h("button", {
                class: "open-session primary",
                type: "button",
                text: "Open session",
                onclick: function () {
                  openSession(it.session_id);
                },
              })
            : null,
        ]),
        h("header", { class: "item-head" }, [
          avatar(agentName, it.agent_avatar, false),
          h("div", null, [
            h("h1", { class: "item-title", text: it.title || "Untitled session" }),
            h("div", { class: "item-meta" }, [
              h("span", { class: "chip state-" + it.state, text: STATE_LABEL[it.state] || it.state }),
              h("span", { text: agentName }),
              ORIGIN_LABEL[it.origin] ? h("span", { text: ORIGIN_LABEL[it.origin] }) : null,
              h("span", { title: when(it.last_activity_at), text: "active " + ago(it.last_activity_at) }),
              h("span", { class: "muted", text: counts.join(" · ") }),
            ]),
          ]),
        ]),
        h("div", { class: "item-grid" }, [
          h("div", null, [
            field("Last reply", it.summary, "summary"),
            field("Last prompt", it.last_prompt, "prompt"),
            h("section", { class: "field files" }, [
              h("h3", { text: "Files touched" }),
              files.length
                ? h(
                    "ul",
                    null,
                    files.map(function (f) {
                      return h("li", { text: f });
                    })
                  )
                : h("p", { class: "muted", text: "No file edits recorded." }),
            ]),
          ]),
          h("section", { class: "field events" }, [h("h3", { text: "Timeline" }), timeline(it.session_id)]),
        ]),
      ])
    );
  }

  // ------------------------------------------------------------------ start

  root.replaceChildren(h("p", { class: "loading", text: "Loading…" }));
  loadAgents()
    .catch(function () {
      /* the board still works; cards fall back to the names items carry */
    })
    .then(route);
})();
