/*
 * Monitor — the install's own numbers, an Octopus application that ships with
 * it (apps-in-the-conversation.md §7), for whoever operates the box: an admin,
 * or the operator before there are accounts (multi-tenancy.md §8). It was a
 * page under Manage until 2026-12-13 (Archer: it is a view, like AgentBoard,
 * and opens beside a conversation as one).
 *
 *   #/<window>   1h | 24h (default) | 7d | 30d
 *
 * It stores nothing. It reads /api/v1/monitor/overview with the token it was
 * opened with (the `octopus_app_token` cookie the Octopus page sets on the
 * app's own path), which answers only an admin.
 */
(function () {
  "use strict";

  var WINDOWS = ["1h", "24h", "7d", "30d"];

  /** Column labels the raw SQL aliases do not read well as. */
  var HEADINGS = {
    n: "count", ok_n: "ok", avg_ms: "avg", max_ms: "max", p50_ms: "p50", p95_ms: "p95", p99_ms: "p99",
    last_seen: "last seen", error_code: "error", installation: "connector", metric: "measure", kind: "what",
  };

  /** What each measure is, in words: the server's names are for queries
   *  (interaction-review.md §2.7). An unknown one is shown as it is. */
  var NAMES = {
    engine_pss_mb: "engine memory (MB)",
    engine_process_count: "engines running",
    held_process_count: "engines held open",
    server_pss_mb: "Octopus's memory (MB)",
    mcp_sidecar_pss_mb: "connector helpers' memory (MB)",
    mcp_sidecar_count: "connector helpers running",
    turn: "turns",
    access: "sign-ins and API use",
    bg_task: "background tasks",
    connector_call: "connector calls",
    connector_reconnect_needed: "connectors needing a new sign-in",
    connector_refresh: "connector sign-ins renewed",
    connector_revoke: "connectors disconnected",
    delegation: "requests between Agents",
    http: "web requests",
    refresh: "sign-ins renewed",
    schedule_fire: "scheduled runs",
  };

  var root = document.getElementById("root");
  var meta = document.getElementById("meta");
  var picker = document.getElementById("window");
  var framed = window.parent !== window;

  function token() {
    var m = document.cookie.match(/(?:^|;\s*)octopus_app_token=([^;]*)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  /** An element, with strings as text — never as markup. */
  function h(tag, attrs, children) {
    var el = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined || v === false) return;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : v);
    });
    (children || []).forEach(function (c) {
      if (c !== null && c !== undefined && c !== false) el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return el;
  }

  function heading(key) {
    return HEADINGS[key] || key.replace(/_/g, " ");
  }

  function cell(key, value) {
    if (value === null || value === undefined) return "—";
    if ((key === "metric" || key === "kind") && typeof value === "string") return NAMES[value] || value;
    if (key === "last_seen" && typeof value === "number") {
      return new Date(value * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
    }
    if (/_ms$/.test(key) && typeof value === "number") {
      return value >= 1000 ? (value / 1000).toFixed(1) + "s" : Math.round(value) + "ms";
    }
    if (typeof value === "number") return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(2);
    return String(value);
  }

  /** One report as a table; an empty one says so, since a blank panel reads as
   *  "nothing wrong" when it means "nothing recorded". Wider than its box, the
   *  first column stays and the right edge says there is more until the
   *  reader has scrolled to it. */
  function table(title, rows) {
    if (!rows || !rows.length) {
      return h("section", null, [h("h2", { text: title }), h("p", { class: "muted", text: "Nothing recorded in this window." })]);
    }
    var cols = Object.keys(rows[0]);
    var scroll = h("div", { class: "scroll" }, [
      h("table", null, [
        h("thead", null, [h("tr", null, cols.map(function (c) { return h("th", { text: heading(c) }); }))]),
        h("tbody", null, rows.map(function (r) {
          return h("tr", null, cols.map(function (c) {
            return h("td", { class: typeof r[c] === "number" ? "num" : null, text: cell(c, r[c]) });
          }));
        })),
      ]),
    ]);
    var more = h("div", { class: "more", "aria-hidden": "true", text: "more →" });
    var box = h("div", { class: "table" }, [more, scroll]);
    function measure() {
      more.hidden = scroll.scrollLeft + scroll.clientWidth >= scroll.scrollWidth - 1;
    }
    scroll.addEventListener("scroll", measure, { passive: true });
    if (typeof ResizeObserver === "function") new ResizeObserver(measure).observe(scroll);
    requestAnimationFrame(measure);
    return h("section", null, [h("h2", { text: title }), box]);
  }

  function windowNow() {
    var w = location.hash.replace(/^#\/?/, "");
    return WINDOWS.indexOf(w) >= 0 ? w : "24h";
  }

  function drawPicker(current) {
    picker.replaceChildren.apply(picker, WINDOWS.map(function (w) {
      return h("button", {
        type: "button",
        "aria-pressed": w === current ? "true" : "false",
        text: w,
        onclick: function () { location.hash = "#/" + w; },
      });
    }));
  }

  var loading = 0;

  function load() {
    var w = windowNow();
    drawPicker(w);
    if (framed) window.parent.postMessage({ type: "octopus:v1:location", target: "#/" + w, title: "last " + w }, location.origin);
    var mine = ++loading;
    fetch(location.origin + "/api/v1/monitor/overview?window=" + encodeURIComponent(w), {
      headers: { Authorization: "Bearer " + token() },
      cache: "no-store",
    })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (body) { return { res: res, body: body }; });
      })
      .then(function (got) {
        if (mine !== loading) return;
        var res = got.res, body = got.body;
        if (!res.ok) {
          // 503 is the honest "no metrics file yet", not a failure; 403 is a
          // person who does not operate this install.
          var why = res.status === 403
            ? "Monitor is for whoever operates this install."
            : (body && typeof body.detail === "string" && body.detail) || "Request failed (" + res.status + ")";
          meta.textContent = "";
          root.replaceChildren(h("p", { class: "notice", text: why }));
          return;
        }
        var turns = (body.counts || []).filter(function (c) { return c.kind === "turn"; })[0];
        meta.textContent = (turns ? Number(turns.n).toLocaleString() : "0") + " turns · last " + w;
        root.replaceChildren(
          table("activity", body.counts),
          table("turns", body.turns),
          table("top errors", body.errors),
          table("resources", body.resources),
          h("p", { class: "muted", text: "Kept 30 days." }),
          h("details", { class: "operators" }, [
            h("summary", { text: "For operators" }),
            h("p", null, [
              "Anything not shown here is a query away — ",
              h("code", { text: "octopus monitor --since " + w }),
              ", or sqlite3 against octopus-metrics.db.",
            ]),
          ])
        );
      })
      .catch(function (e) {
        if (mine !== loading) return;
        root.replaceChildren(h("p", { class: "notice", text: "Could not reach Octopus: " + e.message }));
      });
  }

  document.getElementById("refresh").addEventListener("click", load);
  window.addEventListener("hashchange", load);
  load();
})();
