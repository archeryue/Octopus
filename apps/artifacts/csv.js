/* CSV / TSV for the Artifacts app's table view (RFC 4180: quoted fields,
 * doubled quotes, newlines inside quotes, CRLF or LF). Returns rows of
 * strings; the caller puts them in the page as text, never as markup. */
(function () {
  "use strict";

  /** At most `limit` rows; `truncated` says whether there were more. */
  function parse(text, delimiter, limit) {
    var rows = [];
    var row = [];
    var field = "";
    var quoted = false;
    var i = 0;
    var s = String(text);
    if (s.charCodeAt(0) === 0xfeff) i = 1; // a byte-order mark is not data
    for (; i < s.length; i++) {
      var c = s.charAt(i);
      if (quoted) {
        if (c === '"') {
          if (s.charAt(i + 1) === '"') {
            field += '"';
            i++;
          } else {
            quoted = false;
          }
        } else {
          field += c;
        }
        continue;
      }
      if (c === '"' && field === "") {
        quoted = true;
      } else if (c === delimiter) {
        row.push(field);
        field = "";
      } else if (c === "\n" || c === "\r") {
        if (c === "\r" && s.charAt(i + 1) === "\n") i++;
        row.push(field);
        field = "";
        rows.push(row);
        row = [];
        if (rows.length > limit) break;
      } else {
        field += c;
      }
    }
    if (field !== "" || row.length) {
      row.push(field);
      rows.push(row);
    }
    var truncated = rows.length > limit;
    return { rows: truncated ? rows.slice(0, limit) : rows, truncated: truncated };
  }

  window.ArtifactCsv = { parse: parse };
})();
