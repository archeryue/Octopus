/*
 * Usage — what this account spent, by engine, Agent and model
 * (docs/plans/usage.md §9), an Octopus application that ships with it.
 *
 *   #/<range>/<by>/<per>[/<weekday>-<hour>]
 *     range  7d | 30d (default) | 90d | all
 *     by     backend (default) | agent | model
 *     per    week (default) | day
 *     week   the weekday and hour a week starts at — a plan's reset (mon-0)
 *
 * It stores nothing. It reads /api/v1/usage with the token it was opened with
 * (the `octopus_app_token` cookie the Octopus page sets on the app's own
 * path), in the browser's own time zone. Every amount is a list-price
 * equivalent of the tokens the engines reported, not a bill.
 */
(function () {
  "use strict";

  var RANGES = [["7d", "7 days"], ["30d", "30 days"], ["90d", "90 days"], ["all", "All"]];
  var SPLITS = [["backend", "Engine"], ["agent", "Agent"], ["model", "Model"]];
  var PERS = [["week", "Week"], ["day", "Day"]];
  var DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  var DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  // The validated categorical order (usage.md §9): a colour follows its
  // series, so it is fixed by the series' all-time rank, never the range's.
  var SERIES = ["--series-1", "--series-2", "--series-3", "--series-4", "--series-5", "--series-6", "--series-7"];
  var OTHER = "~rest";

  var root = document.getElementById("root");
  var meta = document.getElementById("meta");
  var controls = document.getElementById("controls");
  var framed = window.parent !== window;
  var zone = (Intl.DateTimeFormat().resolvedOptions().timeZone) || "UTC";
  var palettes = {}; // by → [keys in colour order]
  var last = null;   // the last answers drawn, for a redraw on resize

  function token() {
    var m = document.cookie.match(/(?:^|;\s*)octopus_app_token=([^;]*)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  /** An element, with strings as text — never as markup. */
  function h(tag, attrs, children) {
    var el = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      var v = attrs[k];
      if (v == null || v === false) return;
      if (k === "text") el.textContent = v;
      else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : v);
    });
    (children || []).forEach(function (c) {
      if (c == null) return;
      el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return el;
  }

  var SVGNS = "http://www.w3.org/2000/svg";
  function s(tag, attrs) {
    var el = document.createElementNS(SVGNS, tag);
    Object.keys(attrs || {}).forEach(function (k) { el.setAttribute(k, attrs[k]); });
    return el;
  }

  function state() {
    var parts = location.hash.replace(/^#\/?/, "").split("/");
    var range = RANGES.some(function (r) { return r[0] === parts[0]; }) ? parts[0] : "30d";
    var by = SPLITS.some(function (r) { return r[0] === parts[1]; }) ? parts[1] : "backend";
    var per = PERS.some(function (r) { return r[0] === parts[2]; }) ? parts[2] : "week";
    var wk = /^(mon|tue|wed|thu|fri|sat|sun)-(\d{1,2})$/.exec(parts[3] || "");
    var weekStart = wk ? wk[1] : "mon";
    var weekHour = wk ? Math.min(23, parseInt(wk[2], 10)) : 0;
    return { range: range, by: by, per: per, weekStart: weekStart, weekHour: weekHour };
  }

  function go(next) {
    var st = Object.assign(state(), next);
    location.hash = "#/" + [st.range, st.by, st.per, st.weekStart + "-" + st.weekHour].join("/");
  }

  function money(v) {
    var n = Number(v) || 0;
    return "$" + n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function compact(v) {
    var n = Number(v) || 0;
    if (n >= 1e9) return (n / 1e9).toFixed(n >= 1e10 ? 0 : 1) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M";
    if (n >= 1e4) return (n / 1e3).toFixed(0) + "K";
    return n.toLocaleString();
  }

  function when(iso, withTime) {
    if (!iso) return "—";
    var d = new Date(iso);
    var opts = { month: "short", day: "numeric", timeZone: zone };
    if (withTime) { opts.hour = "2-digit"; opts.minute = "2-digit"; }
    return d.toLocaleString(undefined, opts);
  }

  function inTokens(c) {
    return (c.input_tokens || 0) + (c.cache_write_5m_tokens || 0) + (c.cache_write_1h_tokens || 0);
  }

  function drawControls(st) {
    function group(label, items, current, key) {
      return h("div", { class: "group", role: "group", "aria-label": label }, items.map(function (it) {
        var o = {}; o[key] = it[0];
        return h("button", {
          type: "button",
          "aria-pressed": it[0] === current ? "true" : "false",
          text: it[1],
          onclick: function () { go(o); },
        });
      }));
    }
    var children = [
      group("Range", RANGES, st.range, "range"),
      group("Split by", SPLITS, st.by, "by"),
      group("Per", PERS, st.per, "per"),
    ];
    if (st.per === "week") {
      var day = h("select", { "aria-label": "Week starts on", onchange: function (e) { go({ weekStart: e.target.value }); } },
        DAYS.map(function (d, i) { return h("option", { value: d, selected: d === st.weekStart, text: DAY_NAMES[i] }); }));
      var hours = [];
      for (var i = 0; i < 24; i++) hours.push(h("option", { value: String(i), selected: i === st.weekHour, text: (i < 10 ? "0" : "") + i + ":00" }));
      var hour = h("select", { "aria-label": "at", onchange: function (e) { go({ weekHour: parseInt(e.target.value, 10) }); } }, hours);
      children.push(h("label", { class: "week" }, ["Weeks start", day, hour]));
    }
    controls.replaceChildren.apply(controls, children);
  }

  function api(path, params) {
    var q = Object.keys(params).filter(function (k) { return params[k] != null; })
      .map(function (k) { return encodeURIComponent(k) + "=" + encodeURIComponent(params[k]); }).join("&");
    return fetch(location.origin + "/api/v1/usage/" + path + "?" + q, {
      headers: { Authorization: "Bearer " + token() },
      cache: "no-store",
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (body) {
        if (!res.ok) {
          var why = (body && typeof body.detail === "string" && body.detail) || "Request failed (" + res.status + ")";
          throw new Error(why);
        }
        return body;
      });
    });
  }

  /** The colour of each series: its all-time rank, so a range never repaints it. */
  function colours(by, groups) {
    var order = palettes[by] || [];
    var map = {};
    groups.forEach(function (g) {
      var i = order.indexOf(g.key);
      map[g.key] = i >= 0 && i < SERIES.length ? "var(" + SERIES[i] + ")" : null;
    });
    return map;
  }

  function tiles(sum) {
    var t = sum.totals;
    function tile(label, value, sub) {
      return h("div", { class: "tile" }, [
        h("div", { class: "label", text: label }),
        h("div", { class: "value", text: value }),
        sub ? h("div", { class: "sub", text: sub }) : null,
      ]);
    }
    return h("div", { class: "tiles" }, [
      tile("List-price equivalent", money(t.cost_usd),
        t.unpriced_records ? t.unpriced_records.toLocaleString() + " records of models with no list price" : null),
      tile("Input tokens", compact(inTokens(t)), "plus " + compact(t.cache_read_tokens) + " read from cache"),
      tile("Output tokens", compact(t.output_tokens),
        t.reasoning_tokens ? compact(t.reasoning_tokens) + " of them thinking" : null),
      tile("Model calls", compact(t.records), null),
    ]);
  }

  function chart(sum, colour) {
    var buckets = sum.buckets;
    if (!buckets.length) return h("p", { class: "notice", text: "Nothing spent in this range." });
    // The series shown: those with a colour; the rest fold into one.
    var shown = sum.groups.filter(function (g) { return colour[g.key]; }).map(function (g) { return g.key; });
    var hasRest = sum.groups.some(function (g) { return !colour[g.key]; });
    var label = {};
    sum.groups.forEach(function (g) { label[g.key] = g.label; });
    var keys = shown.concat(hasRest ? [OTHER] : []);
    function segs(b) {
      var out = shown.map(function (k) { return [k, b.by_group[k] || 0]; });
      if (hasRest) {
        var rest = 0;
        Object.keys(b.by_group).forEach(function (k) { if (shown.indexOf(k) < 0) rest += b.by_group[k]; });
        out.push([OTHER, rest]);
      }
      return out;
    }
    function fill(k) { return k === OTHER ? "var(--series-other)" : colour[k]; }
    function name(k) { return k === OTHER ? "Everything else" : label[k]; }

    var card = h("div", { class: "card" });
    card.appendChild(h("ul", { class: "legend" }, keys.map(function (k) {
      var sw = h("span", { class: "swatch" }); sw.style.background = fill(k);
      return h("li", null, [sw, name(k)]);
    })));

    var width = Math.max(320, card.clientWidth || root.clientWidth - 26 || 640);
    var height = 240, left = 52, right = 8, top = 8, bottom = 26;
    var plotW = width - left - right, plotH = height - top - bottom;
    var max = Math.max.apply(null, buckets.map(function (b) { return b.cost_usd; }).concat([0.01]));
    var step = niceStep(max / 4);
    var yMax = Math.ceil(max / step) * step;
    var svg = s("svg", { class: "chart", viewBox: "0 0 " + width + " " + height, role: "img",
      "aria-label": "List-price equivalent per " + sum.per + ", split by " + sum.by });

    for (var v = 0; v <= yMax + 1e-9; v += step) {
      var y = top + plotH - (v / yMax) * plotH;
      svg.appendChild(s("line", { class: "grid", x1: left, x2: width - right, y1: y, y2: y }));
      var t = s("text", { class: "tick", x: left - 8, y: y + 4, "text-anchor": "end" });
      t.textContent = "$" + (step >= 1 ? Math.round(v).toLocaleString() : v.toFixed(2));
      svg.appendChild(t);
    }

    var band = plotW / buckets.length;
    var bar = Math.max(2, Math.min(24, band * 0.7));
    var labelEvery = Math.max(1, Math.ceil(buckets.length / Math.floor(plotW / 64)));
    var tip = h("div", { class: "tip", hidden: true });

    buckets.forEach(function (b, i) {
      var x = left + band * i + (band - bar) / 2;
      var g = s("g", { class: "col" });
      var y0 = top + plotH;
      var parts = segs(b).filter(function (p) { return p[1] > 0; });
      parts.forEach(function (p, j) {
        var hgt = (p[1] / yMax) * plotH;
        var gap = j < parts.length - 1 ? 2 : 0; // the surface gap between segments
        var hh = Math.max(0, hgt - gap);
        var yTop = y0 - hgt;
        var isTop = j === parts.length - 1;
        var r = isTop ? Math.min(4, hh, bar / 2) : 0;
        var d = "M" + x + "," + (yTop + hh) +
          "V" + (yTop + r) +
          (r ? "Q" + x + "," + yTop + " " + (x + r) + "," + yTop : "") +
          "H" + (x + bar - r) +
          (r ? "Q" + (x + bar) + "," + yTop + " " + (x + bar) + "," + (yTop + r) : "") +
          "V" + (yTop + hh) + "Z";
        var seg = s("path", { class: "seg", d: d });
        seg.style.fill = fill(p[0]);
        g.appendChild(seg);
        y0 -= hgt;
      });
      if (i % labelEvery === 0) {
        var t = s("text", { class: "tick", x: x + bar / 2, y: height - 8, "text-anchor": "middle" });
        t.textContent = when(b.start);
        svg.appendChild(t);
      }
      // A hit target the whole band tall and wide, bigger than the mark.
      var hit = s("rect", { class: "hit", x: left + band * i, y: top, width: band, height: plotH });
      function show() {
        Array.prototype.forEach.call(svg.querySelectorAll(".col"), function (c) { c.classList.toggle("dim", c !== g); });
        var rows = segs(b).filter(function (p) { return p[1] > 0; }).sort(function (a, c) { return c[1] - a[1]; });
        var span = (sum.per === "week" ? 7 : 1) * 864e5;
        var end = new Date(new Date(b.start).getTime() + span - 1);
        var sofar = end > new Date() ? " (so far)" : "";
        tip.replaceChildren(
          h("div", { class: "when", text: (sum.per === "week" ? "Week of " + when(b.start, true) + " – " + when(end) : when(b.start)) + sofar }),
          h("div", null, rows.map(function (p) {
            var sw = h("span", { class: "swatch" }); sw.style.background = fill(p[0]);
            return h("div", { class: "row" }, [sw, h("span", { class: "name", text: name(p[0]) }), h("span", { class: "v", text: money(p[1]) })]);
          })),
          h("div", { class: "total" }, [h("span", { text: "Total" }), h("span", { class: "v", text: money(b.cost_usd) })]),
          h("div", { class: "row muted", text: compact(inTokens(b)) + " in · " + compact(b.cache_read_tokens) + " cache read · " + compact(b.output_tokens) + " out" })
        );
        tip.hidden = false;
        var cx = (left + band * i + band / 2) / width * card.clientWidth;
        var w = tip.offsetWidth;
        tip.style.left = Math.max(4, Math.min(card.clientWidth - w - 4, cx - w / 2)) + "px";
        tip.style.top = "36px";
      }
      function hide() {
        tip.hidden = true;
        Array.prototype.forEach.call(svg.querySelectorAll(".col"), function (c) { c.classList.remove("dim"); });
      }
      hit.addEventListener("mouseenter", show);
      hit.addEventListener("mouseleave", hide);
      hit.addEventListener("click", show);
      svg.appendChild(g);
      svg.appendChild(hit);
    });
    card.appendChild(svg);
    card.appendChild(tip);
    return card;
  }

  function niceStep(raw) {
    if (raw <= 0) return 1;
    var p = Math.pow(10, Math.floor(Math.log10(raw)));
    var f = raw / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p;
  }

  function groupTable(sum, colour) {
    var total = sum.totals.cost_usd || 0;
    var head = h("tr", null, [sum.by === "backend" ? "Engine" : sum.by === "agent" ? "Agent" : "Model", "Equivalent", "Share", "Input", "Cache read", "Output", "Last used"]
      .map(function (t, i) { return h("th", { class: i && i < 6 ? "num" : null, text: t }); }));
    var rows = sum.groups.map(function (g) {
      var sw = h("span", { class: "swatch" }); sw.style.background = colour[g.key] || "var(--series-other)";
      var pct = total ? g.cost_usd / total * 100 : 0;
      var bar = h("span", { class: "share" }, [h("i")]); bar.firstChild.style.width = Math.min(100, pct) + "%";
      return h("tr", null, [
        h("td", null, [h("span", { class: "name" }, [sw, g.label])]),
        h("td", { class: "num", text: money(g.cost_usd) }),
        h("td", { class: "num" }, [pct.toFixed(pct < 10 ? 1 : 0) + "%", bar]),
        h("td", { class: "num", text: compact(inTokens(g)) }),
        h("td", { class: "num", text: compact(g.cache_read_tokens) }),
        h("td", { class: "num", text: compact(g.output_tokens) }),
        h("td", { text: when(g.last_at, true) }),
      ]);
    });
    return h("div", { class: "table" }, [h("div", { class: "scroll" }, [h("table", null, [h("thead", null, [head]), h("tbody", null, rows)])])]);
  }

  function sessionTable(list) {
    if (!list.length) return h("p", { class: "muted", text: "No conversation spent anything in this range." });
    var head = h("tr", null, ["Conversation", "Agent", "Engine", "Equivalent", "Output", "Last used"]
      .map(function (t, i) { return h("th", { class: i === 3 || i === 4 ? "num" : null, text: t }); }));
    var engines = { "claude-code": "Claude Code", codex: "Codex", antigravity: "Antigravity" };
    var rows = list.map(function (r) {
      var title = r.name || r.session_id;
      var cell = framed
        ? h("a", {
          class: "session", href: "#", text: title,
          onclick: function (e) {
            e.preventDefault();
            window.parent.postMessage({ type: "octopus:v1:session", session_id: r.session_id }, location.origin);
          },
        })
        : h("span", { text: title });
      return h("tr", null, [
        h("td", null, [h("span", { class: "name" }, [cell])]),
        h("td", { text: r.agent_name || "—" }),
        h("td", { text: engines[r.backend] || r.backend }),
        h("td", { class: "num", text: money(r.cost_usd) }),
        h("td", { class: "num", text: compact(r.output_tokens) }),
        h("td", { text: when(r.last_at, true) }),
      ]);
    });
    return h("div", { class: "table" }, [h("div", { class: "scroll" }, [h("table", null, [h("thead", null, [head]), h("tbody", null, rows)])])]);
  }

  function draw(sum, sessions) {
    var colour = colours(sum.by, sum.groups);
    var splitName = sum.by === "backend" ? "engine" : sum.by;
    root.replaceChildren(
      tiles(sum),
      h("section", null, [h("h2", { text: "Per " + sum.per + ", by " + splitName }), chart(sum, colour)]),
      h("section", null, [h("h2", { text: "By " + splitName }), groupTable(sum, colour)]),
      h("section", null, [h("h2", { text: "Conversations that spent most" }), sessionTable(sessions)]),
      h("p", { class: "basis", text: sum.basis })
    );
    meta.textContent = (sum.first_at ? "since " + when(sum.first_at) : "") + " · " + zone;
  }

  var loading = 0;

  function load() {
    var st = state();
    drawControls(st);
    if (framed) {
      window.parent.postMessage({
        type: "octopus:v1:location",
        target: location.hash || "#/30d/backend/week",
        title: "Usage · " + RANGES.filter(function (r) { return r[0] === st.range; })[0][1],
      }, location.origin);
    }
    var mine = ++loading;
    var params = {
      since: st.range, by: st.by, per: st.per, tz: zone,
      week_start: st.weekStart, week_hour: st.weekHour,
    };
    var palette = palettes[st.by]
      ? Promise.resolve()
      : api("summary", { since: "all", by: st.by, per: "week", tz: zone }).then(function (all) {
        palettes[st.by] = all.groups.map(function (g) { return g.key; });
      });
    // The conversations over the very range the summary settled on (it
    // starts a range where its first day or week does).
    api("summary", params)
      .then(function (sum) {
        return Promise.all([
          sum,
          api("sessions", { since: st.range, from: sum.start, to: sum.end, limit: 15 }),
          palette,
        ]);
      })
      .then(function (got) {
        if (mine !== loading) return;
        last = got;
        draw(got[0], got[1]);
      })
      .catch(function (e) {
        if (mine !== loading) return;
        meta.textContent = "";
        root.replaceChildren(h("p", { class: "notice", text: e.message || "Could not reach Octopus." }));
      });
  }

  var resizing = null;
  window.addEventListener("resize", function () {
    clearTimeout(resizing);
    resizing = setTimeout(function () { if (last) draw(last[0], last[1]); }, 150);
  });
  document.getElementById("refresh").addEventListener("click", load);
  window.addEventListener("hashchange", load);
  load();
})();
