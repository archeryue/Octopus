/* Markdown for the Artifacts app — CommonMark's everyday subset: headings
 * (ATX and setext), paragraphs, emphasis, strikethrough, inline and fenced
 * code, block quotes, ordered / unordered / task lists (nested, tight and
 * loose), tables with alignment, rules, links, images, hard breaks.
 *
 * Safety is the point of writing it here rather than vendoring a renderer
 * with an HTML pass-through: this app runs on Octopus's origin, with the
 * user's token, and an artifact is text an agent wrote. So:
 *   - every character of the source is escaped before it reaches the page —
 *     raw HTML in an artifact is shown as the text it is, never parsed;
 *   - a link goes only to http(s), mailto or a fragment, and opens in a new
 *     tab with no opener and no referrer;
 *   - an image loads only from http(s) or an inline raster `data:` URI.
 * Anything else renders as its text.
 */
(function () {
  "use strict";

  // A private-use character can't occur in what `inline` produces around
  // it, so it delimits a protected slot unambiguously.
  var SLOT = String.fromCharCode(0xe000);
  var SLOT_RE = new RegExp(SLOT + "(\\d+)" + SLOT, "g");

  function esc(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(url, image) {
    var u = String(url).trim();
    if (/^https?:\/\//i.test(u)) return u;
    if (image) return /^data:image\/(png|jpe?g|gif|webp);base64,/i.test(u) ? u : null;
    if (/^mailto:/i.test(u) || u.charAt(0) === "#") return u;
    return null;
  }

  function link(href, inner) {
    return '<a href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">' + inner + "</a>";
  }

  // ------------------------------------------------------------- inline

  // `inLink`: the text of a link, where another link cannot be.
  function inline(src, inLink) {
    var slots = [];
    function keep(html) {
      slots.push(html);
      return SLOT + (slots.length - 1) + SLOT;
    }
    var s = String(src);

    // Code spans first: nothing inside one is markup.
    s = s.replace(/(`+)([\s\S]*?[^`])\1(?!`)/g, function (_m, _ticks, code) {
      var body = /^ [\s\S]* $/.test(code) && code.trim() ? code.slice(1, -1) : code;
      return keep("<code>" + esc(body) + "</code>");
    });
    // Backslash escapes: the character itself, never markup.
    s = s.replace(/\\([\\`*_{}\[\]()#+\-.!|~<>])/g, function (_m, c) {
      return keep(esc(c));
    });
    // Images, then links (whose text may itself carry markup). A destination
    // may hold one level of balanced parentheses, as CommonMark's may.
    s = s.replace(
      /!\[([^\]]*)\]\(\s*<?((?:[^()\s<>]|\([^()\s<>]*\))+)>?(?:\s+"([^"]*)")?\s*\)/g,
      function (_m, alt, url, title) {
        var u = safeUrl(url, true);
        if (!u) return keep(esc(alt));
        return keep(
          '<img src="' + esc(u) + '" alt="' + esc(alt) + '"' +
            (title ? ' title="' + esc(title) + '"' : "") +
            ' loading="lazy" referrerpolicy="no-referrer">'
        );
      }
    );
    s = s.replace(/\[([^\]]+)\]\(\s*<?((?:[^()\s<>]|\([^()\s<>]*\))+)>?(?:\s+"[^"]*")?\s*\)/g, function (_m, text, url) {
      var u = safeUrl(url, false);
      var inner = inline(text, true);
      return keep(u ? link(u, inner) : inner);
    });
    if (!inLink) {
      s = s.replace(/<((?:https?:\/\/|mailto:)[^\s>]+)>/gi, function (_m, u) {
        return keep(link(u, esc(u)));
      });
      s = s.replace(/\bhttps?:\/\/[^\s<]*[^\s<.,;:!?)\]'"]/gi, function (u) {
        return keep(link(u, esc(u)));
      });
    }

    s = esc(s);
    s = s
      .replace(/(\*\*|__)(?=\S)([\s\S]*?\S)\1/g, "<strong>$2</strong>")
      .replace(/(^|[^*\w])\*(?=\S)([\s\S]*?\S)\*(?!\*)/g, "$1<em>$2</em>")
      .replace(/(^|[^_\w])_(?=\S)([\s\S]*?\S)_(?![_\w])/g, "$1<em>$2</em>")
      .replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>")
      .replace(/(?: {2,}|\\)\n/g, "<br>\n");
    return s.replace(SLOT_RE, function (_m, n) {
      return slots[Number(n)];
    });
  }

  // -------------------------------------------------------------- blocks

  var FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^`\s]*)/;
  var HEADING = /^ {0,3}(#{1,6})(?:\s+(.*?))?\s*#*\s*$/;
  var RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
  var QUOTE = /^ {0,3}>/;
  var LIST = /^( {0,3})([-*+]|\d{1,9}[.)])(\s+|$)/;
  var TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

  function isTableStart(lines, i) {
    return (
      lines[i].indexOf("|") !== -1 &&
      i + 1 < lines.length &&
      lines[i + 1].indexOf("-") !== -1 &&
      TABLE_SEP.test(lines[i + 1])
    );
  }

  function startsBlock(lines, i) {
    var l = lines[i];
    return (
      FENCE.test(l) || HEADING.test(l) || RULE.test(l) || QUOTE.test(l) ||
      LIST.test(l) || isTableStart(lines, i)
    );
  }

  function cells(row) {
    var r = row.trim();
    if (r.charAt(0) === "|") r = r.slice(1);
    if (r.slice(-1) === "|" && r.slice(-2) !== "\\|") r = r.slice(0, -1);
    var out = [];
    var cur = "";
    for (var k = 0; k < r.length; k++) {
      var c = r.charAt(k);
      if (c === "\\" && r.charAt(k + 1) === "|") {
        cur += "|";
        k++;
      } else if (c === "|") {
        out.push(cur.trim());
        cur = "";
      } else {
        cur += c;
      }
    }
    out.push(cur.trim());
    return out;
  }

  function table(lines, i, out) {
    var head = cells(lines[i]);
    var align = cells(lines[i + 1]).map(function (c) {
      var left = c.charAt(0) === ":";
      var right = c.slice(-1) === ":";
      return left && right ? "center" : right ? "right" : left ? "left" : "";
    });
    function row(tag, values) {
      var html = "<tr>";
      for (var k = 0; k < head.length; k++) {
        var a = align[k] ? ' style="text-align:' + align[k] + '"' : "";
        html += "<" + tag + a + ">" + inline(values[k] || "") + "</" + tag + ">";
      }
      return html + "</tr>";
    }
    var body = [];
    i += 2;
    while (i < lines.length && lines[i].trim() && lines[i].indexOf("|") !== -1) {
      body.push(row("td", cells(lines[i])));
      i++;
    }
    out.push(
      '<div class="md-table"><table><thead>' + row("th", head) + "</thead><tbody>" +
        body.join("") + "</tbody></table></div>"
    );
    return i;
  }

  function list(lines, i, out) {
    var first = lines[i].match(LIST);
    var ordered = /\d/.test(first[2]);
    var start = ordered ? parseInt(first[2], 10) : 1;
    var items = [];
    var loose = false;
    while (i < lines.length) {
      var m = lines[i].match(LIST);
      if (!m || /\d/.test(m[2]) !== ordered) break;
      var indent = m[0].length;
      var body = [lines[i].slice(indent)];
      i++;
      var blank = false;
      while (i < lines.length) {
        var l = lines[i];
        if (!l.trim()) {
          blank = true;
          body.push("");
          i++;
          continue;
        }
        var lead = l.match(/^ */)[0].length;
        if (lead >= indent) {
          if (blank) loose = true;
          blank = false;
          body.push(l.slice(indent));
          i++;
          continue;
        }
        if (blank || startsBlock(lines, i)) break;
        body.push(l.trim()); // a lazy continuation of the item's paragraph
        i++;
      }
      while (body.length && !body[body.length - 1].trim()) body.pop();
      // A blank line between two items of this list makes it loose; one
      // before a list of the other kind just ends this one.
      var next = i < lines.length ? lines[i].match(LIST) : null;
      if (blank && next && /\d/.test(next[2]) === ordered) loose = true;
      items.push(body);
    }
    var tag = ordered ? "ol" : "ul";
    var html = "<" + tag + (ordered && start !== 1 ? ' start="' + start + '"' : "") + ">";
    items.forEach(function (body) {
      var check = body[0].match(/^\[([ xX])\]\s+/);
      var box = "";
      if (check) {
        body[0] = body[0].slice(check[0].length);
        box =
          '<input type="checkbox" disabled' + (check[1] === " " ? "" : " checked") + "> ";
      }
      html += "<li" + (check ? ' class="task"' : "") + ">" + box + blocks(body, !loose) + "</li>";
    });
    out.push(html + "</" + tag + ">");
    return i;
  }

  function blocks(lines, tight) {
    var out = [];
    var i = 0;
    var m;
    while (i < lines.length) {
      var line = lines[i];
      if (!line.trim()) {
        i++;
        continue;
      }
      if ((m = line.match(FENCE))) {
        var fence = m[1];
        var lang = m[2];
        var code = [];
        i++;
        while (i < lines.length && lines[i].trim().indexOf(fence) !== 0) {
          code.push(lines[i]);
          i++;
        }
        i++;
        out.push(
          "<pre><code" + (lang ? ' data-lang="' + esc(lang) + '"' : "") + ">" +
            esc(code.join("\n")) + "</code></pre>"
        );
        continue;
      }
      if ((m = line.match(HEADING))) {
        var n = m[1].length;
        out.push("<h" + n + ">" + inline(m[2] || "") + "</h" + n + ">");
        i++;
        continue;
      }
      if (RULE.test(line)) {
        out.push("<hr>");
        i++;
        continue;
      }
      if (QUOTE.test(line)) {
        var quoted = [];
        while (i < lines.length && lines[i].trim() && (QUOTE.test(lines[i]) || quoted.length)) {
          if (!QUOTE.test(lines[i]) && startsBlock(lines, i)) break;
          quoted.push(lines[i].replace(/^ {0,3}> ?/, ""));
          i++;
        }
        out.push("<blockquote>" + blocks(quoted, false) + "</blockquote>");
        continue;
      }
      if (isTableStart(lines, i)) {
        i = table(lines, i, out);
        continue;
      }
      if (LIST.test(line)) {
        i = list(lines, i, out);
        continue;
      }
      // A paragraph: always takes its first line, so the loop advances.
      // Leading spaces only: two trailing ones are a hard break.
      var para = [line.replace(/^ +/, "")];
      i++;
      var setext = 0;
      while (i < lines.length && lines[i].trim()) {
        if (/^ {0,3}=+\s*$/.test(lines[i])) {
          setext = 1;
          i++;
          break;
        }
        if (/^ {0,3}-+\s*$/.test(lines[i])) {
          setext = 2;
          i++;
          break;
        }
        if (startsBlock(lines, i)) break;
        para.push(lines[i].replace(/^ +/, ""));
        i++;
      }
      var text = inline(para.join("\n"));
      if (setext) out.push("<h" + setext + ">" + text + "</h" + setext + ">");
      else out.push(tight ? text : "<p>" + text + "</p>");
    }
    return out.join("\n");
  }

  function render(markdown) {
    var lines = String(markdown).replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n");
    return blocks(lines, false);
  }

  window.ArtifactMarkdown = { render: render, escape: esc };
})();
