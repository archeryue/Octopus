# Octopus

**Your own AI agents, on your own machine, working while you are away.**

Octopus turns the **Claude Code**, **Codex** and **Antigravity** command lines
into a team of long-lived Agents. You talk to them from a browser on a desk, an
iPad or a phone. They keep their memory, run on schedules, build web apps for
you, use real services and hand work to each other. Octopus runs each CLI
itself, so it costs nothing beyond the subscriptions you already pay for
(Claude, ChatGPT, Google) or an API key.

---

## Why

A coding CLI is a capable agent, but it lives in one terminal window: it stops
when you close the window, forgets you between sessions, and can't reach you
when it needs a decision. Octopus keeps the agent and takes away the terminal:

- **It keeps running.** A conversation goes on with no browser open.
  Schedules fire on time and long jobs finish in the background. When the
  result comes back, the agent takes another turn on it.
- **It remembers.** Every Agent has its own instructions, memory and skills,
  shared by whichever engine it runs on.
- **It can act.** An Agent can schedule itself, ask another Agent, put a
  question to you, publish what it made, and build or update an app.
- **It reaches you anywhere.** The full product works on a phone, and when
  an Agent needs your answer your phone or desktop gets a notification, even
  locked. Outside apps such as Claude, Gemini or any MCP client can also talk
  to your Agents.

## What it looks like

- Every morning an Agent reads the overnight mail and files notes into the
  knowledge-base app it built for you. You read them on your phone over
  coffee.
- From a train you ask your ops Agent to release the staging build. It
  deploys, checks it, and waits until you tap **Confirm** before switching
  traffic.
- A health Agent keeps a dashboard app of your measurements. Each day it adds
  the new numbers, and its chart card updates in the conversation as it works.
- You ask one Agent for a code review. It asks a second Agent to check the
  tests, and both replies land in your conversation.

## The ideas

| | |
|---|---|
| **Agent** | A durable assistant: its instructions, engine, model, memory, skills, connectors, and what it may do. It owns its conversations and schedules. **Octo** is the account's built-in operations Agent. |
| **Engine** | The CLI that does the thinking: Claude Code, Codex or Antigravity, each with a sign-in you add on the Engines page. Every engine looks the same in the transcript. |
| **Conversation** | A session with one Agent and a working directory. You can steer it mid-turn, queue messages, interrupt it, rewind to an earlier message or fork it. |
| **Capability** | A switch on the Agent's page for one kind of action: background tasks, schedules, asking other Agents, asking you, artifacts, apps, writing its own skills, making Agents, making apps, and *Act for you* (anything you can do in the web app except sign in). |
| **`octox`** | The command an Agent runs in its own shell to reach Octopus: `octox schedule create`, `octox agents ask`, `octox apps update`… Each call is allowed only if the Agent has the matching capability. |
| **Application** | A web app an Agent built for you, optionally with a backend. It opens in a panel beside the chat, and it can offer tools to Agents, plus live cards and interactive pages that show up in the conversation. |
| **Connector** | A service an Agent can use: GitHub, Gmail, EndlexAPI (deploys), or any MCP server added by its address. |
| **Channel** | An outside app (Claude, Gemini, an MCP client) that you let in to talk to the Agents you choose. |

## How it fits together

```mermaid
flowchart TB
    you["You<br/>browser on desk · iPad · phone"]
    outside["Claude · Gemini · MCP clients<br/>(Channels)"]

    subgraph server["Octopus server — FastAPI, one port"]
        direction TB
        ui["Web app · REST · WebSocket"]
        v1["/api/v1 — what octox talks to"]
        core["Agents · Conversations<br/>Scheduler · Background tasks · Delegation<br/>Ledger"]
        apps["Applications<br/>pages · backends · tools · cards"]
        conn["Connectors<br/>GitHub · Gmail · EndlexAPI · MCP servers"]
    end

    subgraph runtime["Runtime — per account"]
        engine["Engine process<br/>claude · codex · agy"]
        files["Working directories · memory · history · app data"]
    end

    you --> ui
    outside --> ui
    ui --> core
    core -- "starts a turn" --> engine
    engine -- "octox, from the agent's shell" --> v1
    v1 --> core
    engine -- "tools" --> conn
    core --> apps
    engine --- files
```

**What happens when you send a message:**

1. The server finds the conversation's Agent and builds the turn: the Agent's
   instructions, a guide to the `octox` commands its capabilities allow, its
   skills, its connectors, and its memory directory.
2. It starts the engine's CLI in the conversation's working directory, or
   reuses one it kept open, through the **Runtime**. The Runtime is the one
   interface for every process and file of an account, on this machine by
   default or on another one over a small wire protocol.
3. The engine's output streams back to your browser as text and tool calls.
   It is stored as it arrives, so the turn keeps going if you close the tab.
4. When the Agent runs `octox …`, the call carries a credential that belongs to
   that conversation and works only while it is live, to `/api/v1`. The server checks the Agent's
   capabilities and acts.
5. Some answers arrive later as new turns: a background task finishing,
   another Agent's reply, your answer to a question, a schedule firing.
6. The **Ledger** records what every conversation is doing and the files it
   wrote. Agents read it to avoid stepping on each other, and the
   **AgentBoard** app shows it to you live.

## Quick start

You need Python 3.12+, [bun](https://bun.sh), and at least one of the CLIs
(`claude`, `codex`, `agy`).

```bash
git clone https://github.com/archeryue/Octopus.git && cd Octopus
python3 -m venv .venv && .venv/bin/pip install -e "."
cp .env.example .env                        # set OCTOPUS_AUTH_TOKEN

(cd web && bun install && bun run build)    # the server serves web/dist/
.venv/bin/octopus serve                     # http://localhost:8000
```

1. Open `http://localhost:8000` and enter the token. A fresh install asks you
   to **create the first account**, which becomes the admin.
2. On the **Engines** page, sign in to an engine, or let the CLI's existing
   login be used.
3. Pick **Octo** and say what you want done.

To reach it from your phone, `octopus serve --tunnel` gives a public HTTPS
address in one command. On a phone, add it to the home screen, then turn on
notifications under Account → Notifications so an Agent's questions reach you
(an iPhone or iPad shows them only for Octopus on the home screen).

## From a terminal: `octox`

The command your Agents use works for you too. Sign in once:

```bash
octox login --base https://your-octopus
octox agents list
octox agents ask Octo "summarise what every agent did today"
octox ledger list --active
octox schedule create --prompt "check the backups" --cron "0 9 * * 1-5"
octox apps exec MyApp --data -- git log --oneline -5
```

The output is JSON by default; add `--human` for tables. Exit codes tell you
what went wrong: 2 usage, 3 not found, 4 not allowed, 5 unreachable. See
`octox --help` and `octox <noun> --help` for the rest.

## Accounts and safety

- **Accounts.** One install serves you, or a few people side by side. Each
  account has its own Agents, conversations, apps, sign-ins and workspace.
  New accounts join only by invitation from the admin.
- **Isolation.** Every stored row belongs to an account, and a working
  directory can't reach outside its account's workspace. A test fails for any
  route that forgets to check whose data it serves.
- **Secrets.** Sign-ins and connector tokens are encrypted at rest, under a
  key per account. Rotating the install token is one operation with no
  restart.
- **What Agents may not do.** An Agent acts only through the capabilities
  you give it. Signing in, secrets, accounts, letting an outside app in, and
  answering your own Confirms are never an Agent's to do.

## Running it for real

Octopus ships as a Docker image (`Dockerfile`), built and released by
[EndlexAPI](https://github.com/archeryue/EndlexAPI):

- The tests run inside the build, so no image exists for a commit that fails
  them.
- A new release is first started **passive** on a copy of the live data and
  checked there.
- Going live drains the old release: it refuses new work, finishes what is in
  flight and owes due schedules to the new one. The previous release stays up
  as a read-only mirror.

See [docs/plans/deploy-pipeline.md](docs/plans/deploy-pipeline.md) and
[docs/backup-and-migrate.md](docs/backup-and-migrate.md).

## Development

```bash
.venv/bin/uvicorn server.main:app --reload --port 8000   # backend
cd web && bun dev                                        # frontend, :5173 with HMR

./scripts/check.sh                 # every fast gate: ruff · mypy · pytest · eslint · vitest · tsc
.venv/bin/pytest -m "not real"     # 2,914 backend tests, no CLI or network
.venv/bin/pytest -m real           # 87 tests that drive a live model on every engine
cd web && bun run test             # 757 frontend unit tests
cd web && bun run test:e2e         # 180 browser tests (fast half + real-model half)
```

**Stack:** Python 3.12 · FastAPI · SQLite (WAL) · APScheduler on the backend;
React 19 · TypeScript · Vite · zustand · Tailwind on the frontend. Every
commit passes all of the suites above. [CLAUDE.md](CLAUDE.md) has the rules
for contributing, human or agent.

## Documentation

- [docs/architecture.md](docs/architecture.md): how the system works, piece
  by piece
- [docs/ui-principles.md](docs/ui-principles.md): the rules every interface
  change follows on desk, iPad and phone
- [docs/README.md](docs/README.md): every design plan, with its status
- [docs/connectors-setup.md](docs/connectors-setup.md): setting up GitHub,
  Gmail and custom connectors

## License

[MIT](LICENSE)
