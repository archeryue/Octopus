/* A line diff for the Artifacts app's "Changes from vN"
 * (docs/plans/artifacts-gallery-and-versions.md §5.3).
 *
 * Myers' O((N+M)·D) algorithm — the one `diff` and git use — over the lines
 * left once the common head and tail are set aside, each line interned to a
 * number so a comparison is one integer test. It keeps the frontier of every
 * round to walk the edit script back, which costs O(D²) memory, so the work
 * is bounded on purpose and the caller is told when a pair of files is past
 * it, rather than the page freezing on two unrelated 2 MB logs:
 *
 *   MAX_LINES  lines on either side, after the common head and tail
 *   MAX_EDITS  lines added plus lines removed
 *
 * `lines(a, b)` answers { ops, added, removed } or { tooLarge: reason }.
 * An op is ["=", i, j] (line i of a is line j of b), ["-", i] or ["+", j];
 * `hunks(ops, context)` groups them for display, folding unchanged runs.
 * Everything here is data: the caller puts the lines in the page as text.
 */
(function () {
  "use strict";

  var MAX_LINES = 20000;
  var MAX_EDITS = 2000;

  /** A text's lines; a final newline ends the last line rather than
   * starting an empty one, and CRLF is a line end like LF. */
  function split(text) {
    var s = String(text);
    if (s === "") return [];
    var out = s.split(/\r\n|\n|\r/);
    if (out[out.length - 1] === "") out.pop();
    return out;
  }

  /** The edit script between two arrays of integers, or null past MAX_EDITS. */
  function myers(a, b) {
    var n = a.length;
    var m = b.length;
    var max = Math.min(n + m, MAX_EDITS);
    var off = max + 1;
    var v = new Int32Array(2 * max + 3);
    var trace = [];
    var d, k, x, y;
    for (d = 0; d <= max; d++) {
      // The frontier as it stood before this round, for the walk back.
      trace.push(v.slice(off - d - 1, off + d + 2));
      for (k = -d; k <= d; k += 2) {
        if (k === -d || (k !== d && v[off + k - 1] < v[off + k + 1])) x = v[off + k + 1];
        else x = v[off + k - 1] + 1;
        y = x - k;
        while (x < n && y < m && a[x] === b[y]) {
          x++;
          y++;
        }
        v[off + k] = x;
        if (x >= n && y >= m) return backtrack(trace, n, m);
      }
    }
    return null;
  }

  function backtrack(trace, n, m) {
    var ops = [];
    var x = n;
    var y = m;
    for (var d = trace.length - 1; d >= 0; d--) {
      var v = trace[d];
      var base = d + 1; // trace[d][base + k] is the frontier's x on diagonal k
      var k = x - y;
      var prevK = k === -d || (k !== d && v[base + k - 1] < v[base + k + 1]) ? k + 1 : k - 1;
      var prevX = d === 0 ? 0 : v[base + prevK];
      var prevY = prevX - prevK;
      while (x > prevX && y > prevY) {
        x--;
        y--;
        ops.push(["=", x, y]);
      }
      if (d > 0) {
        if (x === prevX) ops.push(["+", prevY]);
        else ops.push(["-", prevX]);
      }
      x = prevX;
      y = prevY;
    }
    return ops.reverse();
  }

  function lines(before, after) {
    var a = split(before);
    var b = split(after);
    var head = 0;
    while (head < a.length && head < b.length && a[head] === b[head]) head++;
    var tail = 0;
    while (
      tail < a.length - head &&
      tail < b.length - head &&
      a[a.length - 1 - tail] === b[b.length - 1 - tail]
    )
      tail++;
    var midA = a.length - head - tail;
    var midB = b.length - head - tail;
    if (midA > MAX_LINES || midB > MAX_LINES) {
      return { tooLarge: "more than " + MAX_LINES.toLocaleString() + " lines changed" };
    }
    // Intern the middle lines: equal text, equal number.
    var ids = new Map();
    function intern(arr, from, count) {
      var out = new Int32Array(count);
      for (var i = 0; i < count; i++) {
        var s = arr[from + i];
        var id = ids.get(s);
        if (id === undefined) {
          id = ids.size;
          ids.set(s, id);
        }
        out[i] = id;
      }
      return out;
    }
    var core = myers(intern(a, head, midA), intern(b, head, midB));
    if (core === null) {
      return { tooLarge: "more than " + MAX_EDITS.toLocaleString() + " lines added or removed" };
    }
    var ops = [];
    var i;
    for (i = 0; i < head; i++) ops.push(["=", i, i]);
    var added = 0;
    var removed = 0;
    core.forEach(function (op) {
      if (op[0] === "=") ops.push(["=", op[1] + head, op[2] + head]);
      else if (op[0] === "-") {
        removed++;
        ops.push(["-", op[1] + head]);
      } else {
        added++;
        ops.push(["+", op[1] + head]);
      }
    });
    for (i = 0; i < tail; i++) ops.push(["=", head + midA + i, head + midB + i]);
    return { ops: ops, added: added, removed: removed, a: a, b: b };
  }

  /** The ops in display order, with every unchanged run longer than
   * 2·context + 1 folded down to its `context` lines at each changed edge.
   * Answers items: {op} for a line shown, {fold: [ops…]} for a fold. */
  function hunks(ops, context) {
    var out = [];
    var i = 0;
    while (i < ops.length) {
      if (ops[i][0] !== "=") {
        out.push({ op: ops[i] });
        i++;
        continue;
      }
      var j = i;
      while (j < ops.length && ops[j][0] === "=") j++;
      var run = ops.slice(i, j);
      var keepHead = i === 0 ? 0 : context; // lines after the change above
      var keepTail = j === ops.length ? 0 : context; // lines before the change below
      if (run.length > keepHead + keepTail + 1) {
        run.slice(0, keepHead).forEach(function (op) {
          out.push({ op: op });
        });
        out.push({ fold: run.slice(keepHead, run.length - keepTail) });
        run.slice(run.length - keepTail).forEach(function (op) {
          out.push({ op: op });
        });
      } else {
        run.forEach(function (op) {
          out.push({ op: op });
        });
      }
      i = j;
    }
    return out;
  }

  window.ArtifactDiff = {
    lines: lines,
    hunks: hunks,
    split: split,
    MAX_LINES: MAX_LINES,
    MAX_EDITS: MAX_EDITS,
  };
})();
