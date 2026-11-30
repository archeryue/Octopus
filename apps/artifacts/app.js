/* Artifacts — the bundled application (docs/plans/apps-in-the-conversation.md
 * §6.6). Every artifact of the account's: what agents published, what the
 * user sent and saved. Two pages, addressed by the hash so a conversation
 * can link straight to either (octopus.json):
 *
 *   #/                    the list — filter by agent, conversation, kind and
 *                         origin; search by title or path
 *   #/session/<id>        the list, narrowed to one conversation
 *   #/a/<id>              one artifact, rendered, with its details
 *
 * It has no data of its own: it reads the account's artifacts through
 * /api/artifacts with the token it was opened with (the `octopus_app_token`
 * cookie the Octopus page sets on /apps). Everything an artifact contains is
 * put in the page as text, rendered by `markdown.js` (which escapes all of
 * it), or run in a frame with no origin — never as markup of this page,
 * which runs as Octopus.
 */
(function () {
  "use strict";

  var root = document.getElementById("root");
  var framed = window.parent !== window;
  var KINDS = {
    markdown: "Markdown",
    html: "Page",
    table: "Table",
    image: "Image",
    pdf: "PDF",
    code: "Code",
    text: "Text",
    file: "File",
  };
  var GLYPH = {
    markdown: "MD",
    html: "WEB",
    table: "CSV",
    image: "IMG",
    pdf: "PDF",
    code: "</>",
    text: "TXT",
    file: "FILE",
  };
  var ORIGINS = {
    agent: "Published by an agent",
    upload: "Sent by you",
    user: "Saved by you",
  };
  var TABLE_ROWS = 2000;

  var state = {
    items: null,
    error: null,
    q: "",
    agent: "",
    session: "",
    kind: "",
    origin: "",
  };
  var blobUrls = [];
  var renderSeq = 0;

  // ------------------------------------------------------------ plumbing

  function token() {
    var m = document.cookie.match(/(?:^|;\s*)octopus_app_token=([^;]*)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  function api(path, opts) {
    opts = opts || {};
    var headers = { Authorization: "Bearer " + token() };
    return fetch(location.origin + path, {
      method: opts.method || "GET",
      headers: headers,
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
      return res;
    });
  }

  function json(path) {
    return api(path).then(function (res) {
      return res.json();
    });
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

  function size(n) {
    if (n === null || n === undefined) return "";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
    return (n / 1024 / 1024).toFixed(1) + " MB";
  }

  function ago(iso) {
    if (!iso) return "";
    var then = new Date(iso).getTime();
    var s = Math.max(0, Math.round((Date.now() - then) / 1000));
    if (s < 60) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    if (s < 86400 * 7) return Math.round(s / 86400) + " d ago";
    return new Date(iso).toLocaleDateString();
  }

  function when(iso) {
    return iso ? new Date(iso).toLocaleString() : "";
  }

  function forgetBlobs() {
    blobUrls.forEach(function (u) {
      URL.revokeObjectURL(u);
    });
    blobUrls = [];
  }

  function blobUrl(blob) {
    var u = URL.createObjectURL(blob);
    blobUrls.push(u);
    return u;
  }

  function contentUrl(id, download) {
    return "/api/artifacts/" + encodeURIComponent(id) + "/content" + (download ? "?download=1" : "");
  }

  function download(a) {
    return api(contentUrl(a.id, true))
      .then(function (res) {
        return res.blob();
      })
      .then(function (blob) {
        var link = h("a", { href: blobUrl(blob), download: a.name });
        document.body.appendChild(link);
        link.click();
        link.remove();
      });
  }

  function openSession(a) {
    window.parent.postMessage(
      { type: "octopus:v1:session", session_id: a.session_id },
      location.origin
    );
  }

  function show(node) {
    root.replaceChildren(node);
  }

  // ---------------------------------------------------------------- list

  function load() {
    return json("/api/artifacts").then(
      function (items) {
        state.items = items;
        state.error = null;
      },
      function (e) {
        state.error = e.message;
      }
    );
  }

  function options(label, key, pairs) {
    var sel = h(
      "select",
      {
        class: "filter",
        "aria-label": label,
        onchange: function (e) {
          state[key] = e.target.value;
          if (key === "session") {
            location.hash = state.session ? "#/session/" + encodeURIComponent(state.session) : "#/";
            return;
          }
          drawList();
        },
      },
      [h("option", { value: "", text: label })].concat(
        pairs.map(function (p) {
          return h("option", { value: p[0], text: p[1], selected: state[key] === p[0] });
        })
      )
    );
    return sel;
  }

  function distinct(items, idKey, nameKey, fallback) {
    var seen = {};
    var out = [];
    items.forEach(function (a) {
      var id = a[idKey];
      if (!id || seen[id]) return;
      seen[id] = true;
      out.push([id, a[nameKey] || fallback]);
    });
    return out.sort(function (x, y) {
      return x[1].localeCompare(y[1]);
    });
  }

  function matches(a) {
    if (state.agent && a.agent_id !== state.agent) return false;
    if (state.session && a.session_id !== state.session) return false;
    if (state.kind && a.kind !== state.kind) return false;
    if (state.origin && (state.origin === "agent" ? a.origin !== "agent" : a.origin === "agent"))
      return false;
    var q = state.q.trim().toLowerCase();
    if (q && (a.title + " " + a.path).toLowerCase().indexOf(q) === -1) return false;
    return true;
  }

  function row(a) {
    var meta = [a.path];
    if (a.session_name) meta.push(a.session_name);
    meta.push(a.origin === "agent" ? a.agent_name || "An agent" : a.origin === "upload" ? "Sent by you" : "Saved by you");
    return h(
      "a",
      { class: "item" + (a.exists ? "" : " gone"), href: "#/a/" + encodeURIComponent(a.id) },
      [
        h("span", { class: "glyph kind-" + a.kind, text: GLYPH[a.kind] || "FILE", "aria-hidden": "true" }),
        h("span", { class: "item-main" }, [
          h("span", { class: "item-title", text: a.title }),
          h("span", { class: "item-meta", text: meta.join(" · ") }),
        ]),
        h("span", { class: "item-side" }, [
          a.exists
            ? h("span", { class: "item-size", text: size(a.size) })
            : h("span", { class: "badge warn", text: "Missing" }),
          h("span", { class: "item-time", title: when(a.updated_at), text: ago(a.updated_at) }),
        ]),
      ]
    );
  }

  function drawList() {
    if (state.error) {
      show(h("div", { class: "notice" }, [h("p", { text: "Couldn't load artifacts: " + state.error })]));
      return;
    }
    if (!state.items) {
      show(h("div", { class: "loading", text: "Loading…" }));
      return;
    }
    var items = state.items;
    var shown = items.filter(matches);
    var search = h("input", {
      class: "search",
      type: "search",
      placeholder: "Search titles and paths",
      "aria-label": "Search artifacts",
      value: state.q,
      oninput: function (e) {
        state.q = e.target.value;
        var list = document.querySelector(".list");
        var fresh = listBody(items.filter(matches));
        if (list) list.replaceWith(fresh);
      },
    });
    var sessions = distinct(items, "session_id", "session_name", "A conversation");
    if (state.session && !sessions.some(function (s) { return s[0] === state.session; })) {
      sessions.unshift([state.session, "This conversation"]);
    }
    var head = h("header", { class: "bar" }, [
      h("div", { class: "bar-title" }, [
        h("h1", { text: "Artifacts" }),
        h("span", { class: "count", text: String(items.length) }),
      ]),
      search,
    ]);
    var filters = h("div", { class: "filters" }, [
      options("All agents", "agent", distinct(items, "agent_id", "agent_name", "An agent")),
      options("All conversations", "session", sessions),
      options(
        "All kinds",
        "kind",
        Object.keys(KINDS).map(function (k) {
          return [k, KINDS[k]];
        })
      ),
      options("Anyone", "origin", [
        ["agent", "Made by an agent"],
        ["mine", "Sent or saved by you"],
      ]),
    ]);
    // A reload of the list (a focus, a finished fetch) must not take the
    // caret out of the search box mid-word.
    var typing = document.activeElement && document.activeElement.classList.contains("search");
    show(h("div", { class: "page" }, [head, filters, listBody(shown)]));
    if (typing) {
      search.focus();
      search.setSelectionRange(search.value.length, search.value.length);
    }
  }

  function listBody(shown) {
    if (!shown.length) {
      var empty = state.items && state.items.length
        ? "Nothing matches these filters."
        : "Nothing here yet. Files you send, and files your agents publish for you to look at, appear here.";
      return h("div", { class: "list empty" }, [h("p", { text: empty })]);
    }
    return h("div", { class: "list", role: "list" }, shown.map(row));
  }

  function listPage(sessionId) {
    state.session = sessionId || "";
    report(sessionId ? "#/session/" + encodeURIComponent(sessionId) : "#/", "Artifacts");
    drawList();
    load().then(drawList);
  }

  // ---------------------------------------------------------- one artifact

  function viewer(a, seq) {
    var body = h("div", { class: "viewer" });
    if (!a.exists) {
      body.appendChild(
        h("div", { class: "notice" }, [
          h("p", { class: "notice-title", text: "This file no longer exists" }),
          h("p", { text: "It was at " + a.path + (a.session_name ? ", in “" + a.session_name + "”." : ".") }),
        ])
      );
      return body;
    }
    if (!a.renderable) {
      body.appendChild(
        h("div", { class: "notice" }, [
          h("p", { class: "notice-title", text: a.name }),
          h("p", { text: (KINDS[a.kind] || "File") + " · " + size(a.size) + " — too large or not a kind shown here." }),
          h("button", { class: "btn primary", text: "Download", onclick: function () { download(a); } }),
        ])
      );
      return body;
    }
    body.appendChild(h("div", { class: "loading", text: "Loading…" }));
    var wantsText = ["markdown", "html", "table", "code", "text"].indexOf(a.kind) !== -1;
    api(contentUrl(a.id, false))
      .then(function (res) {
        return wantsText ? res.text() : res.blob();
      })
      .then(function (content) {
        if (seq !== renderSeq) return;
        body.replaceChildren(rendered(a, content));
      })
      .catch(function (e) {
        if (seq !== renderSeq) return;
        body.replaceChildren(h("div", { class: "notice" }, [h("p", { text: "Couldn't open it: " + e.message })]));
      });
    return body;
  }

  function rendered(a, content) {
    if (a.kind === "image") {
      return h("div", { class: "image" }, [h("img", { src: blobUrl(content), alt: a.title })]);
    }
    if (a.kind === "pdf") {
      return h("iframe", {
        class: "pdf",
        src: blobUrl(new Blob([content], { type: "application/pdf" })),
        title: a.title,
      });
    }
    if (a.kind === "markdown") {
      var doc = h("article", { class: "md" });
      doc.innerHTML = window.ArtifactMarkdown.render(content); // escapes every character of the source
      return doc;
    }
    if (a.kind === "html") return page(a, content);
    if (a.kind === "table") return grid(a, content);
    return h("pre", { class: "code" }, [h("code", { text: content })]);
  }

  /** An agent's page, running in a frame with no origin: its scripts run,
   * but not as Octopus — no cookies, no storage, no reach into this app. */
  function page(a, html) {
    var wrap = h("div", { class: "html" });
    var frame = h("iframe", {
      class: "html-frame",
      sandbox: "allow-scripts",
      referrerpolicy: "no-referrer",
      title: a.title,
    });
    frame.srcdoc = html;
    var source = h("pre", { class: "code" }, [h("code", { text: html })]);
    var showing = "page";
    var toggle = h("button", {
      class: "btn small",
      text: "Source",
      onclick: function () {
        showing = showing === "page" ? "source" : "page";
        toggle.textContent = showing === "page" ? "Source" : "Page";
        wrap.replaceChildren(toggle, showing === "page" ? frame : source);
      },
    });
    wrap.append(toggle, frame);
    return wrap;
  }

  function grid(a, text) {
    var tsv = /\.tsv$/i.test(a.name);
    var parsed = window.ArtifactCsv.parse(text, tsv ? "\t" : ",", TABLE_ROWS);
    var rows = parsed.rows;
    if (!rows.length) return h("p", { class: "muted", text: "This table is empty." });
    var width = rows.reduce(function (m, r) {
      return Math.max(m, r.length);
    }, 0);
    function cells(tag, values) {
      var out = [];
      for (var k = 0; k < width; k++) out.push(h(tag, { text: values[k] || "" }));
      return out;
    }
    var table = h("table", {}, [
      h("thead", {}, [h("tr", {}, cells("th", rows[0]))]),
      h(
        "tbody",
        {},
        rows.slice(1).map(function (r) {
          return h("tr", {}, cells("td", r));
        })
      ),
    ]);
    return h("div", { class: "grid" }, [
      h("div", { class: "grid-scroll" }, [table]),
      parsed.truncated
        ? h("p", { class: "muted", text: "Showing the first " + TABLE_ROWS + " rows — download it for the rest." })
        : null,
    ]);
  }

  function artifactPage(id) {
    var seq = ++renderSeq;
    show(h("div", { class: "loading", text: "Loading…" }));
    json("/api/artifacts/" + encodeURIComponent(id)).then(
      function (a) {
        if (seq !== renderSeq) return;
        report("#/a/" + encodeURIComponent(a.id), a.title);
        var details = [a.path];
        if (a.exists) details.push(size(a.size));
        if (a.modified_at) details.push("modified " + ago(a.modified_at));
        var who =
          a.origin === "agent"
            ? "Published by " + (a.agent_name || "an agent")
            : ORIGINS[a.origin] || a.origin;
        var actions = [
          a.exists
            ? h("button", { class: "btn", text: "Download", onclick: function () { download(a); } })
            : null,
          framed && a.session_id
            ? h("button", { class: "btn", text: "Open the conversation", onclick: function () { openSession(a); } })
            : null,
          h("button", {
            class: "btn danger",
            text: "Remove",
            title: "Remove it from Artifacts — the file itself stays where it is",
            onclick: function () {
              if (!window.confirm("Remove “" + a.title + "” from Artifacts? The file itself stays where it is.")) return;
              api("/api/artifacts/" + encodeURIComponent(a.id), { method: "DELETE" }).then(function () {
                location.hash = "#/";
              });
            },
          }),
        ];
        show(
          h("div", { class: "page artifact" }, [
            h("header", { class: "bar" }, [
              h("a", { class: "back", href: state.session ? "#/session/" + encodeURIComponent(state.session) : "#/", text: "← All artifacts" }),
              h("div", { class: "actions" }, actions),
            ]),
            h("div", { class: "heading" }, [
              h("span", { class: "glyph kind-" + a.kind, text: GLYPH[a.kind] || "FILE", "aria-hidden": "true" }),
              h("div", {}, [
                h("h1", { text: a.title }),
                h("p", { class: "item-meta", text: details.join(" · ") }),
                h("p", {
                  class: "item-meta",
                  text: who + (a.session_name ? " in “" + a.session_name + "”" : "") + " · " + when(a.created_at),
                }),
              ]),
            ]),
            viewer(a, seq),
          ])
        );
      },
      function (e) {
        if (seq !== renderSeq) return;
        report("#/a/" + encodeURIComponent(id), "Artifacts");
        show(
          h("div", { class: "page" }, [
            h("header", { class: "bar" }, [h("a", { class: "back", href: "#/", text: "← All artifacts" })]),
            h("div", { class: "notice" }, [
              h("p", { class: "notice-title", text: e.status === 404 ? "This artifact was removed" : "Couldn't open it" }),
              h("p", { text: e.status === 404 ? "It is no longer in Artifacts." : e.message }),
            ]),
          ])
        );
      }
    );
  }

  // --------------------------------------------------------------- routing

  function route() {
    forgetBlobs();
    renderSeq++;
    var hash = location.hash || "#/";
    var m = hash.match(/^#\/a\/([^/?#]+)/);
    if (m) return artifactPage(decodeURIComponent(m[1]));
    m = hash.match(/^#\/session\/([^/?#]+)/);
    return listPage(m ? decodeURIComponent(m[1]) : "");
  }

  window.addEventListener("hashchange", route);
  // Back on the list after a while away: what was published meanwhile shows.
  window.addEventListener("focus", function () {
    if (!/^#\/a\//.test(location.hash)) load().then(drawList);
  });
  route();
})();
