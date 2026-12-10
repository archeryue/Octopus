"""Markdown, as each tool writes it, in pieces each tool accepts
(channels.md §4, step 7).

An Agent writes Markdown and knows nothing of the tool. A message is cut
between blocks (inside one only when the block alone is too long) and each
piece is rendered by itself, so no piece can open a code block or a bold run
that the next one was to close.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable

from markdown_it import MarkdownIt
from markdown_it.token import Token

from .contract import Markup

_MD = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


# ------------------------------------------------------------------ markups


def _html_escape(s: str) -> str:
    return html.escape(s, quote=False)


def _mrkdwn_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class _Writer:
    """Walks the parse and writes one markup. A subclass is only its spelling."""

    strong = em = strike = ("", "")
    code = ("", "")
    fence = ("", "")
    quote: Callable[[str], str] = staticmethod(  # type: ignore[assignment]
        lambda s: "\n".join(f"> {ln}" if ln else ">" for ln in s.split("\n"))
    )

    def escape(self, s: str) -> str:
        return s

    def link(self, text: str, href: str) -> str:
        return text if not href or text == href else f"{text} ({href})"

    # ------------------------------------------------------------- inline

    def inline(self, tokens: list[Token]) -> str:
        out: list[str] = []
        links: list[tuple[str, int]] = []
        for t in tokens:
            if t.type == "text":
                out.append(self.escape(t.content))
            elif t.type == "code_inline":
                out.append(self.code[0] + self.escape(t.content) + self.code[1])
            elif t.type in ("softbreak", "hardbreak"):
                out.append("\n")
            elif t.type in ("strong_open", "strong_close"):
                out.append(self.strong[t.nesting < 0])
            elif t.type in ("em_open", "em_close"):
                out.append(self.em[t.nesting < 0])
            elif t.type in ("s_open", "s_close"):
                out.append(self.strike[t.nesting < 0])
            elif t.type == "link_open":
                links.append((str(t.attrs.get("href", "")), len(out)))
            elif t.type == "link_close" and links:
                href, at = links.pop()
                text = "".join(out[at:])
                del out[at:]
                out.append(self.link(text, href))
            elif t.type == "image":
                out.append(self.link(self.escape(t.content or "image"), str(t.attrs.get("src", ""))))
            elif t.content:
                out.append(self.escape(t.content))
        return "".join(out)

    # ------------------------------------------------------------- blocks

    def blocks(self, tokens: list[Token]) -> str:
        """Top-level blocks, a blank line between."""
        return "\n\n".join(self._blocks(tokens)).strip("\n")

    def _blocks(self, tokens: list[Token]) -> list[str]:
        out: list[str] = []
        i = 0
        while i < len(tokens):
            t = tokens[i]
            if t.nesting == 1:
                j = _closing(tokens, i)
                inner = tokens[i + 1 : j]
                if t.type == "paragraph_open":
                    out.append(self.inline(inner[0].children or []))
                elif t.type == "heading_open":
                    out.append(self.heading(self.inline(inner[0].children or [])))
                elif t.type in ("bullet_list_open", "ordered_list_open"):
                    out.append(self._list(t, inner))
                elif t.type == "blockquote_open":
                    out.append(self.quote(self.blocks(inner)))
                elif t.type == "table_open":
                    out.append(self._table(inner))
                i = j + 1
                continue
            if t.type in ("fence", "code_block"):
                out.append(self.fence[0] + self.escape(t.content.rstrip("\n")) + self.fence[1])
            elif t.type == "hr":
                out.append("———")
            elif t.type == "inline":
                out.append(self.inline(t.children or []))
            elif t.content:
                out.append(self.escape(t.content))
            i += 1
        return out

    def heading(self, text: str) -> str:
        # A bold run inside a heading would close the heading's own.
        bare = text.replace(self.strong[0], "").replace(self.strong[1], "") if self.strong[0] else text
        return self.strong[0] + bare + self.strong[1]

    def _list(self, opened: Token, inner: list[Token]) -> str:
        ordered = opened.type == "ordered_list_open"
        number = int(opened.attrs.get("start", 1))
        lines: list[str] = []
        i = 0
        while i < len(inner):
            j = _closing(inner, i)
            mark = f"{number}. " if ordered else "• "
            body = "\n".join(self._blocks(inner[i + 1 : j])).split("\n")
            lines.append((mark + body[0]).rstrip())
            lines.extend((" " * len(mark)) + ln for ln in body[1:])
            number += 1
            i = j + 1
        return "\n".join(lines)

    def _table(self, inner: list[Token]) -> str:
        """No tool here draws a table, so it is laid out in a code block."""
        plain = _Plain()
        rows: list[list[str]] = []
        for t in inner:
            if t.type == "tr_open":
                rows.append([])
            elif t.type == "inline":
                rows[-1].append(plain.inline(t.children or []).replace("\n", " "))
        widths = [max(len(r[c]) if c < len(r) else 0 for r in rows) for c in range(max(map(len, rows)))]
        lines = ["  ".join(cell.ljust(w) for cell, w in zip(r, widths, strict=False)).rstrip() for r in rows]
        lines.insert(1, "  ".join("-" * w for w in widths))
        return self.fence[0] + self.escape("\n".join(lines)) + self.fence[1]


class _Html(_Writer):
    """The HTML Telegram accepts: a few inline tags and `<pre>`."""

    strong, em, strike = ("<b>", "</b>"), ("<i>", "</i>"), ("<s>", "</s>")
    code, fence = ("<code>", "</code>"), ("<pre>", "</pre>")
    quote = staticmethod(lambda s: f"<blockquote>{s}</blockquote>")  # type: ignore[assignment]

    def escape(self, s: str) -> str:
        return _html_escape(s)

    def link(self, text: str, href: str) -> str:
        if not re.match(r"(https?|tg|mailto):", href):
            return text
        return f'<a href="{html.escape(href, quote=True)}">{text}</a>'


class _Mrkdwn(_Writer):
    strong, em, strike = ("*", "*"), ("_", "_"), ("~", "~")
    code, fence = ("`", "`"), ("```\n", "\n```")

    def escape(self, s: str) -> str:
        return _mrkdwn_escape(s)

    def link(self, text: str, href: str) -> str:
        if not re.match(r"(https?|mailto):", href):
            return text
        return f"<{_mrkdwn_escape(href)}|{text.replace('|', '¦')}>"


class _Plain(_Writer):
    pass


_WRITERS: dict[str, type[_Writer]] = {"html": _Html, "mrkdwn": _Mrkdwn, "plain": _Plain}


def _closing(tokens: list[Token], i: int) -> int:
    level = 0
    for j in range(i, len(tokens)):
        level += tokens[j].nesting
        if level == 0:
            return j
    return len(tokens) - 1


def render(text: str, markup: Markup) -> str:
    if markup == "markdown":
        return text.strip("\n")
    return _WRITERS[markup]().blocks(_MD.parse(text))


def _literal(markup: Markup) -> Callable[[str], str]:
    return (lambda s: s) if markup == "markdown" else _WRITERS[markup]().escape


# ------------------------------------------------------------------ pieces


def pieces(text: str, markup: Markup, limit: int | None) -> list[str]:
    """`text` as rendered messages of at most `limit` characters, in order and
    with nothing left out."""
    whole = render(text, markup)
    if not whole.strip():
        # Nothing at all, or Markdown that draws nothing (a lone link
        # definition): then as it was typed, never as silence.
        literal = _literal(markup)
        bits = _fitting(text.strip(), lambda s: limit is None or len(literal(s)) <= limit)
        return [literal(b) for b in bits if b.strip()]
    if limit is None or len(whole) <= limit:
        return [whole]
    out: list[str] = []
    held = ""
    for block in _source_blocks(text):
        joined = f"{held}\n\n{block}" if held else block
        if len(render(joined, markup)) <= limit:
            held = joined
            continue
        if held:
            out.append(render(held, markup))
            held = ""
        *full, rest = _split_block(block, markup, limit)
        out.extend(full)
        held = rest
        if full and len(render(held, markup)) > limit:  # pragma: no cover - _split_block's promise
            raise AssertionError("a split piece is over the limit")
    if held:
        out.append(render(held, markup))
    return [p for p in out if p.strip()]


def _source_blocks(text: str) -> list[str]:
    """The Markdown source, cut at the edges of its top-level blocks."""
    lines = text.split("\n")
    starts = [t.map[0] for t in _MD.parse(text) if t.level == 0 and t.map and t.nesting >= 0]
    edges = [*dict.fromkeys(starts), len(lines)]
    edges[0] = 0
    return [
        b for a, z in zip(edges, edges[1:], strict=False) if (b := "\n".join(lines[a:z]).strip("\n"))
    ]


_FENCE = re.compile(r"^(?P<mark>`{3,}|~{3,})(?P<info>[^\n]*)\n(?P<body>.*?)\n?(?P=mark)[`~]*\s*$", re.S)


def _split_block(block: str, markup: Markup, limit: int) -> list[str]:
    """One block too long for one message. All but the last piece come back
    rendered; the last comes back as source, so what follows can join it."""
    fence = _FENCE.match(block)
    if fence:
        mark, info = fence["mark"], fence["info"]
        units = fence["body"].split("\n")

        def wrap(s: str) -> str:
            return f"{mark}{info}\n{s}\n{mark}"

        sep = "\n"
    else:
        units = block.split("\n")

        def wrap(s: str) -> str:
            return s

        sep = "\n"
    if len(render(wrap(block if not fence else fence["body"]), markup)) <= limit:
        return [wrap(block if not fence else fence["body"])]

    out: list[str] = []
    held: list[str] = []
    for unit in units:
        for bit in _fitting(unit, lambda s: len(render(wrap(s), markup)) <= limit):
            if held and len(render(wrap(sep.join([*held, bit])), markup)) > limit:
                out.append(render(wrap(sep.join(held)), markup))
                held = []
            held.append(bit)
    return [*out, wrap(sep.join(held))]


def _fitting(line: str, fits: Callable[[str], bool]) -> list[str]:
    """One line as bits that each fit, cut at spaces where there are any."""
    bits: list[str] = []
    while not fits(line):
        lo, hi = 1, len(line)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if fits(line[:mid]) else (lo, mid - 1)
        space = line.rfind(" ", lo // 2, lo)
        cut = space + 1 if space > 0 else lo
        bits.append(line[:cut].rstrip(" ") or line[:cut])
        line = line[cut:]
    return [*bits, line]
