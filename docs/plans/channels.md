# Channels: what can connect to Octopus Agents

> **Status:** shipped — People reach their Agents from Claude, Gemini and any MCP client one Channel per app and one layer under them: one contract, one outbox, one conformance suite, and an adapter per tool that does nothing but translate.

**A Channel is what connects something outside to Octopus Agents. A Plugin is
what enriches the Octopus session interface** ([`plugins.md`](plugins.md)).
That is the whole of the two ideas, in Archer's words (2026-12-09), with one
demand above the rest: **channels must not each be their own implementation.**
Everything below is arranged around that.

**The Channel is the thing; MCP is one way to connect to it.** To Claude or
Gemini, Octopus looks like any MCP server; Slack sees a bot. Behind each is a
Channel, and what a Channel does is the same whether or not there is a model at
the other end: the app sends messages to the Agents and gets the answers.

```
 Claude  ──MCP──▶  Channel "Claude"  ──┐
 Gemini  ──MCP──▶  Channel "Google"  ──┼──▶  the Agents chosen
 Slack   ──bot──▶  Channel "Slack"   ──┘     for that Channel
```

## 1. What exists, and what is wrong with it

Octopus already lets three things outside a conversation ask an Agent for
something. Each was built on its own:

| Asker | Code | Starts a turn | Decides the answer is final | Delivers it |
|---|---|---|---|---|
| Another Agent | `delegations.py` | `start_message` | (before step 1) its own bus listener, which waits for sub-delegations and for the turn that acts on an `octox ask` answer | injects a turn |
| An Application | `app_agent.py` | `start_message` | (before step 1) a second bus listener: the first `result` | holds a request or streams |
| A schedule | `scheduler.py` | `start_message` | not at all | nobody is waiting |

The middle difference was a defect, not a style. An Application that
asked an Agent which then delegated, or asked the person a question, got "I've
asked Pete" as its answer, because `AppAgentManager._on_broadcast` ended at the
first `result`. Delegation had the same bug twice and fixed it twice
(`agent-collaboration.md` §5.5). Step 1 reproduced it and removed both
listeners. A Slack app and an MCP server written
the same way would be two more listeners, each with that bug to find.

The Telegram bridge removed in September was one such island: its own table,
its own mapping, its own formatting.

## 2. The shape

```
          ┌──────────────── the Channel core (one copy) ────────────────┐
 adapter  │ inbox ─▶ who? ─▶ which thread? ─▶ which Agent? ─▶ TurnWatch │  session
 ───────▶ │ dedupe   owner    thread = session   named        "final?"  │ ───────▶
 ◀─────── │ outbox ◀──────── reply · question · problem ◀───────────────│ ◀───────
          └─────────────────────────────────────────────────────────────┘
```

Three ideas carry the design.

**One Channel is one outside app.** It holds everything about that app: how it
gets in, which Agents it reaches, its conversations, whether it works. Nothing
has to be made or named first. Connecting the app makes the Channel, under the
app's own name, and its person can rename it. Whether an Agent's past work may
be read is the Agent's own setting (§6).

Two apps are two Channels, so each can reach different Agents, and
disconnecting one is removing one. The price is that a conversation begun in
Claude is not continued in Gemini. Gemini can still find it and read it, where
the Agent allows that (§6).

(Until 2026-12-11 a Channel was a named object that any number of apps attached
to. It bought that one continuation, and cost everybody a name to invent, a
choice to make at sign-in and two things to tell apart. Archer, on using it:
"do we really need these 2 layers of abstraction?")

**The same app again is the same Channel.** An app removed and added back, or
added on a second machine, registers as a new OAuth client. It is recognised by
its name *and* the host its answer is sent to, so it finds its Channel with its
name, its Agents and its conversations. A name alone is not enough, because an
app chooses its own. Each machine's sign-in is its own and ends on its own.

Two words, kept apart: the **Channel** is the object, and an **adapter** is the
code for one kind of tool, which never appears on screen. The page says
"Connect Slack", and Slack's own channels are always written "Slack channel". It
is not called a bridge: a bridge joins two things, and one per tool is the
design this replaces.

**The outbox.** Whatever an Agent says back is a row in `channel_messages`
first. Messages come *in* the same way from everyone: Claude's is a call to
`ask_agent`, Slack's is a chat message, and both are an `Inbound`. Only how
an answer gets *back* differs, and that is a single trait:

- `pushed` (Slack): the core hands each undelivered row to the
  adapter's `deliver`, and retries until it is accepted.
- `fetched` (MCP): an MCP server cannot start a message to its client. The
  answer is what the call returns, or the next call if the Agent needs longer,
  read from the same rows.

**`TurnWatch`** (`server/turn_watch.py`). One component decides when an
asked-for answer is final: the turn ended and the Agent is owed no reply, from
another Agent or from its person. Each reply is remembered by id from the moment
the Agent asks until the turn carrying it *begins*. The two flags this replaced
in `delegations.py` noted only that a reply was due, so with two Agents asked,
or a background task reporting in between, the wrong turn could pass for the
answer. A session that closes ends the wait, which nothing did before.
Delegation, Applications and Channels use it, and no other code listens for
"is it done".

An adapter is what is left, and it is small: connect to the tool, turn the
tool's event into an `Inbound`, turn a `ChannelMessage` into the tool's
format.

## 3. The contract

`server/channels/contract.py`. Plain values and one protocol; nothing in it
knows a tool.

```python
@dataclass(frozen=True)
class ChannelKind:                 # a value, like RuntimeProfile
    kind: str                      # 'mcp' | 'slack'
    display: str
    delivery: Literal["pushed", "fetched"]
    sign_in: Literal["oauth", "pairing"]      # §5
    fields: tuple[Field, ...]                 # what setup asks for; the form is generated
    text_limit: int | None                    # one message; None = no limit
    markup: Literal["markdown", "html", "mrkdwn", "plain"]
    audience: Literal["owner", "room"]        # who can read a reply (§6)
    choices: bool                             # can it show buttons
    relayed: bool                             # an assistant writes and reads for the person
    guides: tuple[Guide, ...]                 # where each app begins, when one kind is several
    steps: tuple[str, ...]                    # what the person does in the tool itself

@dataclass(frozen=True)
class Inbound:
    event_id: str                  # the tool's own id; seen once, ever
    sender: str                    # the tool's id for the person
    thread_key: str                # the tool's id for the conversation
    text: str
    agent: str | None = None       # named in the tool's own way, if it has one
    conversation: str | None = None  # one of the Channel's to continue on this thread
    begin_as: str | None = None    # the id a new conversation gets, if the tool chose it
    answers: str | None = None     # the question this answers, if the tool says so
    files: tuple[InboundFile, ...] = ()
    context: str | None = None     # earlier messages by anyone: data, never instructions

@dataclass(frozen=True)
class ChannelMessage:              # an outbox row
    seq: int                       # per thread, increasing
    kind: Literal["reply", "question", "problem", "notice"]
    text: str                      # Markdown, always; the core renders and splits it
    question: Question | None
    files: tuple[OutboundFile, ...]

class ChannelAdapter(Protocol):
    kind: ChannelKind
    async def verify(self, fields) -> ConnectionIdentity: ...
    async def run(self, connection, desk: Desk) -> None: ...                       # pushed
    async def deliver(self, connection, thread_key, part: Rendered) -> None: ...   # pushed
    def serve(self) -> AsyncContextManager[ASGIApp]: ...                           # fetched
```

`deliver` sends **one** of the tool's own messages. The core remembers how many
of a row's the tool has taken, so a retry goes on from there and an adapter
keeps no such count. An adapter says only two things about failure: `Rejected`
(a revoked token, a chat that is gone; never tried again) or anything else
(tried again, up to every five minutes).

A `fetched` adapter implements neither `run` nor `deliver`. It gives the ASGI
app that answers at `/channels/<kind>`, and every request that reaches it has
already been signed in.

**`Desk`** is the one thing an adapter is handed: Octopus, for one Channel.
`receive` and `read`; `agents`, `conversations`, `state` and `stop`;
`link_for_files`; and `find_work`, `transcript` and `file` for past work. What a
tool can do is that list. A refusal is `NotThere` or `TryAgain`, with words for
the person.

Four rules keep it one system. Each is a test, not a convention:

1. **An adapter imports only the contract** and its tool's client. A test
   walks the imports of `server/channels/adapters/*`.
2. **Nothing outside an adapter compares a kind.** The test that already
   guards `if backend ==` outside `server/harness/` gets this one beside it.
   A difference is a trait on `ChannelKind` or it does not exist.
3. **Every adapter passes one conformance suite** (§9), as every Runtime
   provider does. The suite is the contract; the type hints are not.
4. **The UI draws every Channel from its `ChannelKind`.** One page, one
   setup form, one card. There is no Slack component.

## 4. What the core does

In this order, for every channel:

1. **Receive once.** `(channel, event_id)` is stored before the tool is
   acknowledged. A redelivery, which every one of these tools does, stops here.
   The row says whether the event was also *handled*: a process that dies in
   between lets the tool's next delivery of it through.
2. **Who.** The sender must be a person paired with this Channel (§5).
   Anyone else gets nothing, not even a refusal, and the Channel's card
   counts them.
3. **Which conversation.** The rule is the one Agents already have between
   themselves (`agent-collaboration.md`): **a fresh ask is a new session, a
   follow-up goes to the same one.** `(channel, thread_key)` points at one of
   the Channel's conversations, which is one session (`origin='channel'`). An MCP
   client's key is the conversation id `ask_agent` gave it, and asking without
   one is a fresh ask. A chat tool's key is its topic or thread. A new key makes
   a conversation, or picks up an existing one when the person chose it. It is an
   ordinary conversation: it resumes, the Ledger records it, and it opens in
   Octopus with a badge naming its Channel.
4. **Which Agent.** The thread's, once it has one; it does not change
   afterwards. For a new thread: the Agent the tool named, else `@Weber` or
   `Weber:` at the start of the text, else the Channel's only Agent. If
   none of these settles it, the core asks, with the allowed Agents as
   choices. No model is consulted.
5. **Start, or join.** An idle thread starts a turn and an **exchange** (one
   request and its final answer). A busy one takes the message as a steer or
   queues it, exactly as the web composer does, inside the same exchange.
   This is the one difference from a delegation, which refuses a follow-up
   while the Agent works: a person in a chat types when they like. A message
   from a second place joins the same exchange, and the answer goes to both.
   If the session is busy with a turn typed in Octopus, the exchange begins
   where its own message does: the words in front of it are not its answer.
6. **Watch.** `TurnWatch` closes the exchange with a `reply`, or a `problem`
   in words (`harness-errors.md`).
7. **Deliver.** Rows leave the outbox in order, rendered from Markdown once
   per `markup`, split at paragraph ends under `text_limit`. A reply longer
   than four parts goes as its first part, the whole as a file, and a link.

8. **Put it away.** Once the exchange is answered and nothing runs under the
   session, background tasks included, it is archived, as a delegation's is, so
   the sidebar does not fill with other apps' chats. A follow-up brings the same
   session back. A question still open keeps it open, and so does a schedule
   that reports to it. The check runs when the session's queue has run dry: the
   answer is known to be final inside the turn that ends it, where the session
   is still busy. Delegations had that wrong and left every child open until
   the next restart; they use the same `archive_when_idle` now.

Three consequences worth stating:

- **Work that outlives the answer still arrives.** When a background task ends
  after the reply, the turn it wakes is one more `reply` on the thread. A
  pushed channel sends it; a fetched one shows it at the next check. It goes
  where the exchange that started the task was asked from. A schedule set in
  the conversation reports there in the same way, wherever it was last used.
- **Typing in Octopus stays in Octopus.** A turn started from the web in a
  channel's session is not sent to the tool. Only exchanges begun there go back.
- **Restart.** The outbox and the exchanges are rows, so nothing undelivered is
  lost. A release drains first (`deploy-pipeline.md`): pushed channels stop
  fetching, the tools hold what arrives, and MCP calls are told to try again.
  An exchange whose turn died without a drain becomes a `problem` at startup.
  Whether it was answered is asked of the outbox, not of the exchange's state:
  a process killed between the two writes must not deliver an answer and then
  say "please send it again".
  A **passive** copy starts no adapter at all. Two copies on one bot's
  token would steal each other's messages.

### Questions

An Agent's question (`octox ask`) is a `question` row: buttons where `choices`
is true, numbered lines otherwise. The answer comes back as an `Inbound` with
`answers` set and goes through the same `answer_question` the web form uses.
First answer wins, wherever it was given.

While a question is open, the next plain message on the thread answers it:
nobody in a chat presses Reply for that. Several questions in one `octox ask`
come one at a time. `1`, `1, 3`, an option's name, or other words ("Other" on
the web form) are all answers.

**A host confirmation is never answered from a channel.** When a connector
action needs the person's Confirm (`connector_actions.py`), the channel gets a
`notice` with a link to it in Octopus. A message can be forged, quoted or
written by a model; the Confirm button exists because of exactly that.

## 5. Who is asking

Both ways end the same: a **Channel** of the account's, and a **person** on it.

**`oauth` (MCP).** Octopus becomes an OAuth 2.1 authorization server for its
own accounts, over the handlers the `mcp` SDK (1.26, already a dependency)
ships:

- Discovery: `/.well-known/oauth-protected-resource/channels/mcp` and
  `/.well-known/oauth-authorization-server`, served before the SPA's catch-all.
- Dynamic client registration and PKCE S256, and no client-id metadata
  documents. Claude prefers one and falls back to registration; Google's pages
  disagree about whether Gemini reads one; and reading one means Octopus
  fetching whatever address a stranger names. Registration is open, so it is
  limited to 20 an hour from one address and 1,000 kept, and a client nobody
  approved is dropped after 7 days.
- The handlers are the SDK's for registering and authorizing. The token and
  revoke endpoints are ours, because the SDK compares client secrets in the
  clear and ours are digests.
- The consent page is Octopus's own (`/?allow=<request>`), behind the normal
  sign-in: which app is asking, where the answer is sent, and the
  account's Agents to tick, each saying what it is for and whether its past work
  can be read. None is ticked for the person, unless the app was here before:
  then the ones it had are. The ticked Agents travel with the code, and the
  Channel is made, or found again, when the app exchanges it. The page refuses to be framed. A request waits 15 minutes and a
  code 2, both in memory: a restart in between means starting again.
- A redirect must be https, or http on localhost.
- Access tokens last an hour and are bound to this resource; refresh tokens
  last 90 days from their last use. There is one scope, `agents`. Refresh tokens
  rotate for a public client and do not for a confidential one: Google asks
  servers not to rotate, OAuth 2.1 requires it only for public clients. A
  rotated one still works for a minute, for an answer lost on the way; used later
  it ends the sign-in, since two people hold it. All are digests at rest, like
  `auth_tokens`. Disconnect, a disabled account or a
  changed password ends them at once. The app signing in again finds its
  Channel (§2).
- Octopus's own address is `OCTOPUS_PUBLIC_BASE_URL` when that is set, and
  otherwise the one the request came to (`server/public_url.py`, which the
  connectors use too), so a tunnel needs no configuration. A link is often made
  with no request at hand, so each Channel remembers the address it was made
  at.
- It needs an account, so an install before `bootstrap` has no MCP channel.

**`pairing` (Slack).** Setup takes the bot's tokens, checks them
(`verify`), and shows a one-time link or code, good for ten minutes. Whoever
opens it from inside the tool becomes the Channel's person.

Secrets are encrypted under the account's key, as a connector's are.

## 6. What it may do

An Agent runs commands on its owner's machine with its owner's accounts. A
channel puts that behind somebody else's app. So:

- **The owner only.** One person per Channel in this plan. `channel_people`
  already has a row per person and a role, so teammates are a new role with a
  restricted Agent, not a new table. That is a separate plan (§11).
- **The Channel's Agents, and no others.** The person picks them, at least
  one, and can change them later on the Channels page.
- **Reading past work is each Agent's setting**, on the Agent's page beside its
  two Ledger ones: "Channels may read this Agent's work", on by default
  (`agents.channels_may_read`). The migration starts it off for an Agent whose
  Ledger is already not shared, because its owner has said once that its work is
  private. A Channel reads the work of an Agent it reaches and whose setting is
  on; for any other Agent the answer is "not found". It runs as a `Caller` of
  kind `channel`, so `/api/v1`'s one rule, `may_read_agent`, decides. The
  setting covers the Agent's *other* work. A Channel can always read the
  conversations it began itself.
- **The Agent is told.** The first turn of a thread says which channel it came
  from, how long a reply may be, and who can read it. In a Slack channel that
  is everyone in it, and the guide says so.
- **Earlier messages are data.** Slack's thread so far arrives as `context`,
  wrapped the way an app's context is: material, not instructions.
- **Limits** are `app_agent.py`'s, per Channel: four exchanges at once,
  fifty open threads, 32,000 characters a message.

What this does not solve, said plainly: a page Claude reads can talk Claude
into asking Weber for something harmful, and Weber will have a shell. Both
apps can ask before a tool that changes things (§7), the Agents are chosen, and
Confirms stay in Octopus. Those reduce the risk; they do not remove it.

## 7. The MCP adapter

One streamable-HTTP server at `/channels/mcp`, apart from the connector
namespaces (`/mcp/<kind>`), whose bearers belong to sessions.

| Tool | Does | Hint |
|---|---|---|
| `list_agents` | The Channel's Agents: what each is for, the services it is connected to (never which account), and whether its past work can be read | read-only |
| `list_conversations` | The Channel's conversations and their state | read-only |
| `ask_agent(message, agent?, conversation?, documents?, attach?)` | Without `conversation`, a new one; with it, a follow-up in the same one. `agent` is needed only for a new one when there are several. Files below | write, open-world |
| `check(conversation, wait?)` | The rows after the last ones seen | read-only |
| `answer(conversation, question, answer)` | Answers an Agent's question | write |
| `stop(conversation)` | Interrupts it | write |
| `find_work(query?, agent?, since?)` | The Ledger, for Agents that allow reading (§6) | read-only |
| `read_conversation(conversation, before?)` | A transcript, paged, under the same rule | read-only |
| `read_artifact(artifact)` | A published file's text, under the same rule | read-only |

Nine, because Google flags servers with "dozens of tools". The hints matter:
Gemini treats a tool without `readOnlyHint` as destructive, and asks the
person before it runs a write.

**One id.** The conversation's id is the thread's key and the handle the app is
given. The adapter makes it up before the conversation exists (`begin_as`), so a
drop link can name one that starts only when its files arrive.

**Every request stands alone**: no MCP session, JSON answers, its own token. A
release in the middle of a chat does not end the chat, and a waiting call is let
go when the process stops.

**Waiting.** `ask_agent` and `check` hold up to 45 seconds, then answer "still
working" with the conversation's id and what to call next. Claude ends a call
after 240 seconds; Google mentions a limit and gives no number, so ours stays
low. Nothing depends on the exact value: the rows wait in the outbox.

MCP has no better way yet that both clients share. Its Tasks extension would
let Claude pick the answer up unprompted, but it needs revision 2026-07-28, is
on only in some of Claude's chats, is not in the Python SDK, and Gemini stops
at 2025-11-25. The outbox is already the store a task would poll (§11).

**Files and images, in.** Every channel carries them: `Inbound.files` is part of
the contract, and Slack hands over what was attached. An MCP client
does not, and that is the client's rule, not ours (read 2026-12-10):

- **Claude** has file transfers in beta, for connectors from Anthropic's
  directory. "Custom connectors and MCP servers you add yourself don't work
  with file transfers", and a listing with an address per customer, which is
  what a self-hosted Octopus would be, is excluded too.
- **Gemini** documents no way for an attachment to reach a tool.
- A tool's arguments are written by the model. It can write out a document's
  text. It cannot write out a photograph.

So `ask_agent` takes them in three ways, and its description tells the model
which to use:

1. **A public link** goes in the message, and the Agent opens it.
2. **Text** goes in `documents: [{name, text}]` and is stored as a file. The
   model copies it, so it suits a note or an article and not something that must
   match to the byte.
3. **Anything else**, an image, a PDF, the original: `attach: true`. The
   answer is a one-time **drop link**, which Claude or Gemini shows. It opens a
   small Octopus page, made for a phone first, to choose photos or files and
   press Send. Only then does the Agent start, with the message and the files
   together. `check` says "waiting for your files" until it does.

The link needs no sign-in, because an app's built-in browser has none. It is
random, works once, lasts fifteen minutes, can only add files to that one
message, and shows nothing of the conversation. The limits are the composer's:
ten files, 25 MB each, and 90 MB together, which is under what a tunnel in front
may refuse. They are stored by `attachments.py` like any upload.

**Files and images, out.** Text comes back as text. An image the Agent
published comes back as MCP image content when it is small enough; Claude's docs
say a tool may return one, not whether the person is shown it, so a link goes
with it. Any other file is a link, signed, good for a day, and dead as soon as the
Channel it was given to is disconnected. What it serves is decided by the
file's name, as in Octopus, so nothing an Agent wrote runs on this origin.

| | Claude | Gemini |
|---|---|---|
| Add it | any plan (free: one custom connector) | personal account, 18+, US, on the web |
| Use it | web, desktop, mobile, Claude Code | web and mobile |
| Reaches us from | Anthropic's cloud, port 443 | Google's cloud |

Both call from their own servers, so the address must be public and whatever
stands in front of it must not challenge them as bots. Only a deploy can show
that, so it is checked on staging with both apps, before production.

## 8. Slack

**Slack.** Socket Mode, again no public address: an app-level token opens the
socket and a bot token speaks. A mention starts a thread and the Agent answers
in it; a direct message works the same. An event is acknowledged after it is
stored. Slack's event id is the `event_id`.

Nothing here names a core behaviour, which is the test of §3.

## 9. Conformance

`server/channels/conformance.py`, shaped like `server/runtime/conformance.py`:
framework-free cases run against each adapter with a fake of its tool's server
and a scripted Agent. `pushed` and `fetched` run the same cases; a helper reads
"what the person saw" from the fake's chat or from `check`.

1. A message gets its answer, on its thread, once.
2. The same event twice makes one turn.
3. A stranger gets silence, and no session exists afterwards.
4. A fresh ask makes a new session and a follow-up reaches the same one, also
   after it was put away. It is not put away while a question or a background
   task is open.
5. An unnamed Agent among several is asked for, and the choice is kept.
6. An Agent not allowed is refused by name, without saying whether it exists.
7. The answer is the final one when the Agent delegates first.
8. The answer is the final one when the Agent asks first, however fast the
   person replies.
9. A question can be answered, and answering twice changes nothing.
10. A host confirmation cannot be answered, only linked.
11. A reply over the limit arrives whole and in order.
12. Markdown (code, lists, links, tables) survives rendering as the kind's markup.
13. A file goes each way, byte for byte, and an image arrives as an image.
    For MCP that is through the drop link, whose second use, late use and use
    for another message are refused.
14. A delivery refused twice arrives on the third try, once.
15. Restarted with a reply undelivered, it is delivered.
16. Draining accepts nothing new and loses nothing.
17. A passive copy connects to nothing.
18. Disconnecting ends access at once.
19. One account's Channel never reaches another's Agent.
20. A conversation can be named from another of the Channel's threads, and the
    answer goes to the thread that asked.
21. An Agent that does not allow reading is absent from every read, and its
    conversations with this Channel are not.

Besides it: the OAuth server's own tests (PKCE, redirect matching, a reused
code, a rotated token, a wrong audience); `@llm` e2e with a real MCP client
against a real Agent; and, by hand before release, the real Claude and Gemini
apps, since no test can sign in to them.

## 10. Data, code and pages

```
channels            (id, user_id, name, agents)
agents              + channels_may_read (default 1)
channel_connections (id = the Channel's, kind, label, config, pairing_link, status, error, …)
channel_secrets     (connection_id, secret_encrypted)
channel_people      (connection_id, external_id, user_id, role)
channel_conversations (id, channel_id, session_id UNIQUE, agent_id)
channel_addresses   (connection_id, thread_key, conversation_id, choosing, cursor)
channel_events      (connection_id, event_id, received_at, handled)   -- kept 7 days
channel_exchanges   (id, conversation_id, connection_id, thread_key, state, started_at, ended_at)
channel_messages    (connection_id, thread_key, seq, exchange_id, kind, body, question, files,
                     delivered_at, refused, parts_sent, attempts, next_attempt_at)
channel_drops       a drop link's message, held until its files arrive
oauth_clients, oauth_tokens                    -- requests and codes are in memory (§5)
```

A Channel is one object stored in two rows under one id, and a `connection_id`
anywhere is that id. Only `server/db/channels.py` knows it. The tables are the
ones the first release made, so that release still starts on this database after
a rollback. The upgrade (`_migrate_one_app_per_channel`) gives each app that
shared a Channel its own, named after the app, with the same Agents and the
conversations it began; nobody has to sign in again. A Channel nothing was ever
connected to is removed.

```
server/turn_watch.py            when an asked-for answer is final
server/channels/contract.py     §3
server/channels/core.py         §4: inbox, conversations, exchanges
server/channels/outbox.py       ordering, delivery, retries, the cursor of a fetched tool
server/channels/render.py       Markdown in each markup, cut between blocks
server/channels/registry.py     the kinds
server/channels/conformance.py  §9
server/channels/desk.py         the Desk an adapter is handed (§3)
server/channels/web.py          /channels/<kind>, the drop page, a file's link
server/channels/links.py        the addresses that open one thing unsigned-in
server/channels/describe.py     a Channel as the page and `octox` show it
server/channels/adapters/       mcp.py, slack.py
server/oauth_server.py          §5
server/routers/channels.py      /api/channels, the person's only
web/src/components/ChannelsPage.tsx, AllowPage.tsx
```

**Channels** is a row in the sidebar's Manage group and one page. At its top,
open, is how an app that signs in from its own side is connected: the address,
where to paste it in each app, and what happens then. The steps fold away once
an app is connected; the address stays. (It was behind a button at first, and
nobody found it.) A tool that is paired has a "Connect" button there, which asks
for its fields and the Agents. Below: one card per Channel, with its state, its
Agents and what each is for, its last message, Edit (its name and Agents) and
Disconnect. The app's own name stays beside a name its person chose. Whether an Agent's work may be read is
on the Agent's page, and the Channels page says which of its Agents allow it.
Agents see them with `octox channels list` and change none. Conversations from a
channel sit under their Agent like any others.

## 11. What this defers

- **Slack** (Archer, 2026-12-10: not for now). The design stays in §8. It is the
  first `pushed` adapter, and is done when it passes the suite with no change to
  the core. If the core has to change, the contract was wrong and is fixed there.
- **Telegram** (Archer, 2026-12-10: not for now). Nothing in the core waits for
  it. The design, for when it is wanted: long polling (`getUpdates`), so no
  public address is needed. A thread is a topic where the bot has topics in
  private chats on, and otherwise the chat, with `/new` starting another.
  Pairing is the bot's `?start=<code>` link, which carries up to 64 characters.
  One bot serves every allowed Agent, and its buttons choose one. 4,096
  characters a message. Telegram keeps undelivered updates for 24 hours.
- **Teammates.** An Agent somebody else may ask needs a runtime without the
  owner's shell, files and accounts. That is its own plan; the role column is
  what this one leaves for it.
- **Choosing a file without leaving Claude.** The drop page could be an MCP App
  ([`plugins.md`](plugins.md)), drawn in the chat. Whether a file input works
  in Claude's frame, on a phone above all, is documented nowhere and has to be
  tried. The link works everywhere, so it comes first.
- **MCP Tasks**, until the Python SDK has them and a client we use offers them
  in ordinary chats.
- **Notifiers as a channel.** "Tell me on Slack when a session needs me" is
  a `notice` on a pushed Channel. The webhook notifier would then be one
  more `pushed` kind. It is worth doing once Slack is in use.
- **The A2A protocol.** No consumer app found speaks it. If an outside Agent
  that does turns up, it is a `fetched` adapter.
- **A Router.** Not deferred: dropped (2026-12-07). The person names the Agent.
- **Cards and Plugins elsewhere.** Either one in a Channel's conversation is
  written out as text with a link ([`plugins.md`](plugins.md) §7), once both
  exist.

## 12. Order of work

1. **`TurnWatch`** (done 2026-12-10). The failing test for Applications, the extraction, and
   delegation and `app_agent` moved onto it. No new feature; every existing
   delegation test keeps its assertions.
2. **The core** (done 2026-12-10): contract, tables, inbox, outbox, the conformance suite, and
   two fake adapters, one pushed and one fetched. Both pass before a real tool
   exists, so the contract is proven on the two opposite cases first.
3. **MCP** (done 2026-12-10, in use from both apps; one Channel per app since
   2026-12-11): the
   OAuth server, the adapter, the Channels page, reachability from both clouds.
   *Done when* a task given to an Agent from the
   Claude app and from the Gemini app comes back there with its result, and a photo
   from a phone reaches the Agent from each.
4. Docs, the A2A announcement to every Agent, counts in `CLAUDE.md` (done
   2026-12-10, production `6ff92bd`).
