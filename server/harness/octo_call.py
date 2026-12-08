"""Which shell tool calls are `octox` commands (octo-cli.md §8.4).

The conversation draws cards for some of what an agent does through Octopus —
a background task's chip, an app link, an artifact, an app tool's data card, a
delegation. Those used to be MCP tool calls, recognised by name. They are now
shell commands, so the harness says which shell calls are `octox` and what they
asked for, as `{noun, verb, args}` on the tool-use frame and on every message
read back, and the UI keys its cards on that.

Two halves. Getting the command string out of a shell tool call is a fact about
the CLI, so each profile does it (`RuntimeProfile.shell_command`). Reading the
command is the same everywhere, and uses `octox`'s own parser, so a command is
recognised exactly when `octox` would run it the same way.

A command is recognised when its last command is an `octox` call whose output
nothing redirects: its stdout ends the tool's result, and a card reads the last
JSON line of that (`web/src/lib/octoCall.ts`), so what earlier commands printed
does not get in the way. Codex in particular batches a turn's work into one
script — check memory, write a file, then `octox artifacts publish` it. Before
the call: anything. In it: `VAR=value` assignments and a trailing `2>&1`. After
it: nothing but a `;` or a line end. A pipe, a redirect to a file, a command
after it, a background `&` or a subshell around it: not recognised, since the
output a card would read is no longer `octox`'s.
"""

from __future__ import annotations

import contextlib
import functools
import io
import re
import shlex
from typing import Any

from .events import HarnessEvent

_OPERATORS = ";&|<>()\n"
# Operator words that end one command and start the next. A lone `|` (or `|&`)
# is a pipe: it joins two commands' output, so it does not end one.
_SEPARATORS = {"&&", "||", ";", "&", "\n", ";;"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_UNREADABLE = object()
# The command's name, and the one it had until 2026-12-08 (octo-cli.md §8.9).
# A transcript keeps the commands it ran under the old name, and its cards are
# recomputed on every read, so they are still read as calls.
COMMAND_NAMES = frozenset({"octox", "octo"})


@functools.cache
def _parser() -> Any:
    from ..octo.cli import build_parser

    return build_parser()


def _parse(argv: list[str]) -> Any:
    """`argv` read exactly as `octox` reads it (`octo.cli.parse_args`), on a
    parser built once."""
    from ..octo.cli import prepare_argv

    return _parser().parse_args(prepare_argv(argv))


def _words(script: str) -> list[str] | None:
    """The script's words, with shell operators — line ends included — as
    words of their own; None when it does not lex (an unclosed quote)."""
    lexer = shlex.shlex(script, posix=True, punctuation_chars=_OPERATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def _is_separator(word: str) -> bool:
    if word in _SEPARATORS:
        return True
    # The lexer runs adjacent operators together (`;\n`, `&&\n`).
    return set(word) <= set(";&\n|") and word not in ("|", "|&") and "\n" in word


def _last_command_argv(script: str) -> Any:
    """`octox`'s argv if the script's last command is a plain `octox` call,
    None if it is something else, `_UNREADABLE` if the script does not lex."""
    words = _words(script)
    if words is None:
        return _UNREADABLE
    # A `;` or line end after the last command closes it; a background `&`
    # does not (its output then arrives after whatever ran next).
    while words and words[-1] in (";", "\n", ";\n"):
        words = words[:-1]
    if words[-3:] == ["2", ">&", "1"]:
        words = words[:-3]
    last: list[str] = []
    for w in words:
        if _is_separator(w):
            last = []
        else:
            last.append(w)
    if not words or _is_separator(words[-1]) or any(set(w) <= set(_OPERATORS) for w in last):
        return None  # ends in `&`, or pipes / redirects / a subshell in the call
    while last and _ASSIGNMENT.match(last[0]):
        last = last[1:]
    if not last or last[0].rsplit("/", 1)[-1] not in COMMAND_NAMES:
        return None
    return last[1:]


def _octo_argv(command: str) -> list[str] | None:
    """The argv of the `octox` call that ends `command`, if one does.

    Read from the end: the last line first, then the last two, and so on until
    the text lexes, so a heredoc or quoted prose earlier in a script (an
    apostrophe in a file being written) cannot make the call at its end
    unreadable. A line ending in a backslash continues the next."""
    lines = command.replace("\\\n", " ").rstrip().split("\n")
    for start in range(len(lines) - 1, -1, -1):
        got = _last_command_argv("\n".join(lines[start:]))
        if got is not _UNREADABLE:
            return got
    return None


def recognize(command: str | None) -> dict[str, Any] | None:
    """`{noun, verb, args}` for a command that is an `octox` call, else None.

    `verb` is None for a noun that has none (`octox ask`, `octox whoami`);
    `args` holds what the call was given, by `octox`'s own names. A command
    `octox` would refuse (unknown noun, missing argument, `--help`) is None:
    nothing came of it to draw."""
    if not command:
        return None
    argv = _octo_argv(command)
    if argv is None:
        return None
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            ns = _parse(argv)
    except SystemExit:
        return None
    fields = {k: v for k, v in vars(ns).items() if k not in ("handler", "noun", "verb")}
    return {
        "noun": ns.noun,
        "verb": getattr(ns, "verb", None),
        "args": {k: v for k, v in fields.items() if v is not None and v is not False},
    }


def of_event(profile: Any, event: HarnessEvent) -> dict[str, Any] | None:
    """The `octox` call a live tool-use event makes, through its run's profile."""
    if event.type != "tool_use":
        return None
    return recognize(profile.shell_command(event.tool_name, event.tool_input))


def of_message(tool_name: str | None, tool_input: Any) -> dict[str, Any] | None:
    """The `octox` call a stored tool-use row makes.

    A row does not say which CLI wrote it — a session can change backends — so
    each profile is asked in turn to read it as its own shell call. The first
    that finds an `octox` command wins; a call is one CLI's or the other's, so
    two cannot disagree."""
    if not isinstance(tool_input, dict):
        return None
    from .registry import all_profiles

    for profile in all_profiles():
        found = recognize(profile.shell_command(tool_name, tool_input))
        if found is not None:
            return found
    return None
