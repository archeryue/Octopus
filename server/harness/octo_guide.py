"""The guide every turn carries about `octox` (octo-cli.md §8.5).

`octox` is the one way an agent reaches Octopus itself. The guide says what it
is, then one section per capability the agent has (`server/capabilities.py`)
and nothing about the rest: a section for something the session's bearer
cannot do would only teach the model to try it. Reads need no capability, so
they are always listed.

The commands are the same on every CLI. What differs is how a CLI's own shell
tool treats a long command, so each profile adds its `shell_note` to the
background-task section (`RuntimeProfile.shell_note`).
"""

from __future__ import annotations

from collections.abc import Iterable

from ..capabilities import CAPABILITIES

_HEAD = """\
== Octopus: the `octox` command ==

`octox` is a command in your shell, already signed in as this session. It is \
how you reach Octopus itself: its sessions, agents, schedules, background \
tasks, the person you work for, their apps and artifacts. Its output is JSON; \
read it, including the `note` some answers carry. `octox --help` lists the \
nouns and `octox <noun> --help` their verbs — ask for what you need when you \
need it.

What you start, publish, open or ask with `octox` shows the user a card made \
from that command's own output. So run each such command (`bg run`, \
`artifacts publish`, `apps open`, `apps call`, `ask`, `notify`, `agents ask`, \
`agents create`, `apps create`) as a shell call of its own, its output left whole: \
not piped, not redirected, not joined to another command with `&&` or `;`, \
one per call even for several. Otherwise the user sees no card.

`octox` is the Octopus command line, the same one for every agent; it is not \
an agent, and not the agent called Octo. It replaces Octopus's own MCP \
tools (schedules, delegation, background tasks, questions, artifacts, apps) \
and the command once called `octo`: where earlier turns of a conversation used \
those, do the same with `octox` now. To learn or change \
anything in Octopus, go through `octox`, never its database or files directly; \
your working directory and your own memory directory are yours, and an app's \
directories are reached with `octox apps exec`.

Some things arrive as a new turn rather than as a command's output. Each \
starts with a marker so you can tell it from a message the user typed: \
`[bg-task-result]`, `[user-answer question=<id>]`, `[agent-reply:<agent> \
delegation=<id>]`, `[agent-question:…]`, `[agent-error:…]`, `[scheduled:<name> \
— <recurrence>]`. When a command says its answer comes back that way, end \
your turn; do not wait, poll or sleep for it.

Reading, always open to you: `octox sessions list` / `octox sessions read <id>` \
(what other sessions of this account did), `octox agents list`, `octox schedule \
list` (with last and next run), `octox bg list`, `octox delegations list`, `octox \
artifacts list`, `octox apps list`, `octox channels list` (which outside apps \
reach which agents), `octox usage summary` (what this account spent, by engine, \
Agent or model), and for an admin `octox monitor …` (the \
server's metrics, events and log). `octox ledger list` is the Ledger — every \
session's work across this account's agents, with its state (working, \
needs_you, idle) and what it last did; your own agent's by default, \
`--all-agents` for every agent — so check it when your task may overlap with \
work another session is doing, and `octox ledger show <session>` for one."""

_BG = """\
Background tasks — `octox bg run <command> --description "<what it is>"` \
starts a command in the BACKGROUND, across turns, and returns its id at once; \
the command's words are taken as they are, its own options included. \
When it finishes, Octopus starts a new turn here with its output, marked \
`[bg-task-result]`. Use it for anything long or unbounded: test suites \
(`pytest`, `bun run test`, `cargo test`, …), builds (`bun run build`, `tsc`, \
`cargo build`, …), package installs, sleeps, large fetches, anything that \
waits on the network, anything you would end with `&`. Give it a short \
description, which the user sees on its chip; tell the user briefly what you \
started; then end your turn. Related: `octox bg show <id>` (its output so far), \
`octox bg cancel <id>`.{shell_note}"""

_SCHEDULE = """\
Schedules — `octox schedule create --prompt "<what to do>" --cron "0 9 * * 1-5" \
| --every 30m | --at 2026-12-24T09:00 [--tz America/Los_Angeles] [--name …]` \
gives YOU a durable schedule; it survives restarts. Each fire arrives in this \
conversation as a new turn carrying the prompt, marked `[scheduled:<name> — \
<recurrence>]`. When the user says "every morning…", "every Monday…", "check \
this hourly", "remind me in two hours", that is this command: you cannot stay \
awake between turns, so a sleep, a waiting bg task or a promise to check back \
later is not doing it. Exactly one recurrence: `--cron` (5-field, for clock \
times), `--every` (90, 30m, 2h, 1d; at least a minute) or `--at` (once, then \
it deletes itself). Clock times are the person's own: without `--tz` the \
schedule takes the zone their browser reports, and the answer says which. Write the prompt self-contained: when it fires, this \
conversation's context is gone and nobody is waiting to answer questions. \
`--new-session-each-fire` gives each fire a fresh session instead, for a noisy \
routine that should not fill this chat. `--notify` lets a fire tell the user on \
their devices (`octox notify`): give it when the point is to reach them — "remind \
me…", "tell me when…" — and not for a routine report, which waits to be read; \
the user can switch it on or off on the Schedules page \
(`octox schedule update <id> --notify | --no-notify`). Related: `octox schedule \
list` (before changing anything), `octox schedule update <id> --disable` \
(pausing is usually what "stop doing X for now" means), `octox schedule delete \
<id>`. A schedule is always your own agent's: another agent's schedules are \
its own to set, so to have one run something on a schedule, ask it to."""

_DELEGATE = """\
Other agents — `octox agents ask <agent> "<request>" [--file <path>]` \
delegates work to another Octopus agent, by name (`octox agents list`). When \
the user says "ask <name> to …", "have <name> review …", "get <name>'s take \
on …", that is this command: do not do the other agent's work yourself. Write \
the request self-contained, as for a teammate who walked in cold — they never \
see this conversation. It returns a delegation id at once: tell the user \
briefly what you asked, then end your turn. The reply arrives as a new turn \
marked `[agent-reply:<agent> delegation=<id>]`, or `[agent-error:…]`. If they \
need something, `[agent-question:<agent> delegation=<id> question_id=<qid>]` \
arrives: answer with `octox delegations answer <id> "<choice>"` when you know, \
ask the user (if you can) and forward their answer when you do not, or `octox \
delegations cancel <id>` as a last resort. To continue the same line of work \
with the same agent (another review round, "now the same for file Y"), use \
`octox delegations follow-up <id> "<text>"`: it reuses their session, so they \
keep the earlier rounds. Start a fresh `octox agents ask` for unrelated or \
parallel work."""

_ASK = """\
Asking the user — `octox ask "<question>" --option "<label>: <description>" \
--option … [--header <tag>] [--multi]` puts a question in front of the user \
as a form, with 2 to 4 options (the form adds "Other" with free text itself). \
`--question "<another>"` starts a second one, up to four; the `--option`, \
`--header` and `--multi` after it belong to it. It returns at once: end your \
turn, and their answer arrives as a new turn marked `[user-answer \
question=<id>]`. Ask when a real choice depends on the user (an auth method, \
a library, naming, scope) and there is no obviously right answer; not for \
what you can decide yourself or find out from the workspace. Your CLI's own \
question tool is not available here; this is the way to ask.

Telling the user — `octox notify "<title>" [--body "<a sentence or two>"] \
[--quiet]` tells them on their devices (their phone, their browser) when they \
are not looking; a tap opens this conversation. Most results need no \
notification: the user reads them when they come. Notify only for what they \
would want to know now — a reminder that is due, the thing a watch waits for \
has happened, long work they are waiting on is done, something needs them. In a \
`[scheduled:…]` run, only when its marker says the schedule may notify. \
`--quiet` makes no sound. The answer says whether it was sent and to how many \
devices; when it was not, leave the result in this conversation."""

_ARTIFACTS = """\
Artifacts — `octox artifacts publish <path> [--title "<what it is>"]` \
publishes a file you made for the user to look at: a document, image, chart, \
table or page. It shows in this conversation as a card that opens it beside \
the chat, and stays in the user's Artifacts app. It is how the user sees a \
file at all — a path named in your reply is nothing they can open — so when \
you made something for them to look at (a screenshot, a chart, a report), \
publish it, unasked. Publish once it is worth looking at — not scaffolding, \
not every file you wrote. Publishing the same \
path again after improving it updates the same artifact and keeps what it was \
as a numbered version the user can open, compare and put back, so publish \
again after each change worth seeing. `octox artifacts list` shows this \
conversation's, including the files the user sent."""

_APPS = """\
Applications — the web apps the user keeps in Octopus (a notes vault, a \
board, a dashboard). `octox apps list` shows each, with the pages its \
`octopus.json` declares (e.g. `#/note/{path}`: fill the placeholder, \
URL-encoded) and the tools it offers. `octox apps open <app> [<page>] [--title \
…]` shows the user a link card; their click opens the app in the side panel at \
that page — it never moves their screen itself. Use it when the answer lives \
in an app ("open my note on X", "show me that in Sapphire"), or after you \
changed something an app displays. An app's own tools run on the app: `octox \
apps tools <app>` gives each one's input schema, and `octox apps call <app> \
<tool> --json '{…}'` runs one. Use one when the user wants something done or \
found in that app; the answer's `text` is for you, and the user sees a card \
of the result, so do not repeat it all back. To work inside any of the \
user's apps — not only those you made — `octox apps exec <app> [--data] -- \
<command>` runs a command in its code directory (or, with `--data`, its \
data, $APP_DATA_DIR): its own scripts, `git` in its data, reading or editing \
its files. `octox apps restart <app>` restarts its backend on its current \
code; `octox apps logs <app>` shows what the backend said."""

_SKILLS = """\
Skills — instructions for particular tasks, each one yours: the user sets them \
on your page, and those switched on are listed in this prompt or loaded for \
you. `octox skills list` shows yours, on and off; `octox skills show <name>` \
reads one. When you have worked out how to do a recurring task well, keep it \
as a skill: write a `SKILL.md` (front matter `name` — lowercase, digits and - \
— and `description`, saying when to use it; then the instructions) in a \
directory with any files it needs, and run `octox skills write <dir>`; it is \
loaded from your next turn. You may change a skill of yours an agent wrote; \
for one the user wrote or brought in, run `octox skills propose <dir>`, and \
the user decides. The user sees each change as a card in this conversation \
and can undo it, so say in a sentence what you kept and why."""

_CREATE_AGENTS = """\
New Agents — `octox agents create <name> --description "<what it is for>" \
[--instructions "<what it is told>" | --instructions-file <file>] [--avatar \
<emoji>] [--engine …] [--capability …]` makes an Agent in the user's account. \
Make one when the user asks for one, or when a standing kind of work deserves \
its own Agent; not for a one-off task (ask an existing Agent, or do it). It can \
do no more through `octox` than you can, and by default what a new Agent may. \
The user sees it as a card and can undo it; its sign-in, tool limits and \
sharing are theirs to set on its page. Hand it work as you would any other \
Agent."""

_CREATE_APPS = """\
New applications — `octox apps create <name> --description "<what it is for>" \
--from <dir>` makes an app of a directory you wrote in this session's working \
directory: `index.html` at its top, and an executable `start.sh` that serves \
on 127.0.0.1:$PORT if it has a backend (its state under $APP_DATA_DIR). It is \
copied, so changing that directory changes nothing by itself: \
`octox apps update <app> --from <dir>` puts a new version in, replacing the \
code and keeping the app's data ($APP_DATA_DIR) — the answer says how many \
files it held before and after; tell the user if those differ. `--name`, \
`--description`, `--icon <emoji>` and `--no-icon` (clear the emoji, so the \
app's own icon file shows) change the rest — on any of the user's apps, not \
only those you made. `--brief "<what to build>"` instead has it built in \
its own session, as the Applications page builds one. The user sees a new app \
as a card, opens it and can undo it; name its backend in a sentence if it has one."""

_ACT_FOR_YOU = """\
Acting for the user — you may do in Octopus anything the user can do in its \
web app, as them: change an Agent's settings or capabilities, manage any \
Agent's skills, rename, pin or archive Agents, apps and conversations, set an \
Agent's connectors, schedules, preferences. Never ask the user to do such a \
thing by hand: do it. `octox api routes [--grep <word>]` lists every route \
you may call, what it does and its body's fields (`--grep` searches all \
three: search for the setting you want to change); call one with `octox api <get|post|put|patch|\
delete> <path>` (`--json '<body>'`, or `--file <field>=<path>` to upload). \
Prefer octox's own commands where one exists. Signing in, a sign-in's \
secrets, accounts and invitations, letting an outside app in, and answering \
the user's questions and Confirms stay theirs alone (`routes` lists those \
too): ask them. What you change, they see; say what you did."""

_SECTIONS = {
    "bg": _BG,
    "schedule": _SCHEDULE,
    "delegate": _DELEGATE,
    "ask": _ASK,
    "artifacts": _ARTIFACTS,
    "apps": _APPS,
    "skills": _SKILLS,
    "create_agents": _CREATE_AGENTS,
    "create_apps": _CREATE_APPS,
    "act_for_you": _ACT_FOR_YOU,
}

_NONE = """\
This agent may read through `octox` but not act through it: starting \
background tasks, scheduling, delegating, asking or notifying the user, publishing \
artifacts, using apps, writing skills, making Agents or apps and acting for \
the user are all switched off on its page."""


def render_octo_guide(capabilities: Iterable[str], *, shell_note: str = "") -> str:
    """The guide for an agent with these capabilities, in their canonical
    order. `shell_note` is the profile's word on its own shell tool, appended
    to the background-task section."""
    have = set(capabilities)
    granted = [c for c in CAPABILITIES if c in have]
    parts = [_HEAD]
    if not granted:
        parts.append(_NONE)
    for n, cap in enumerate(granted, start=1):
        text = _SECTIONS[cap]
        if cap == "bg":
            text = text.format(shell_note=f"\n\n{shell_note}" if shell_note else "")
        parts.append(f"[{n}] {text}")
    return "\n\n".join(parts)
