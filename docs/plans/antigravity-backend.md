# Antigravity as a third harness backend

> **Status:** in-progress — Google's Antigravity CLI (`agy`) as a third harness backend beside Claude Code and Codex, driven over ACP, signed in with each person's own Google subscription.

> Octopus runs every turn through one harness contract
> ([`harness-layer.md`](harness-layer.md)): a `RuntimeProfile` value per backend
> and one engine. Claude Code and Codex are the two today. This plan adds the
> third, Antigravity, and keeps every fact about it inside `server/harness/`.
> Unlike the other two it is not driven by a one-shot `-p` process: it speaks
> the Agent Client Protocol (ACP), JSON-RPC over stdio, because only ACP gives
> Octopus steering, permissions, per-session MCP servers, a system-prompt
> append and resume. Every claim below about `agy` was observed on a real
> signed-in turn (agy 1.5.26, 2026-12-08), unless it says otherwise.

---

## 1. What is established

Two probes ran real turns on the user's own subscription through a stdlib ACP
client (frames kept in the sandbox, `agy/probe-out/run{1,2}.jsonl`):

| Question | Answer |
|---|---|
| Sign-in | `agy acp --login` prints a Google OAuth URL (PKCE, redirect `https://antigravity.google/oauth-callback`) and reads the code — or the whole landing URL — from stdin, then prints `Logged in as <email>`. Any browser works; nothing listens on localhost. |
| Where the sign-in lives | `<gemini-dir>/antigravity-cli/antigravity-oauth-token`, mode 0600. `--gemini-dir <abs>` moves *all* of agy's state, and with no D-Bus the token is a file there. `HOME`, `~/.gemini` and `XDG_CONFIG_HOME` are untouched. One directory per credential is the whole isolation — Codex's `CODEX_HOME`, again. |
| Transport | `agy acp` (protocol 1) advertises `loadSession`, session `resume` / `load` / `list` / `close` / `fork`, `mcpCapabilities.http`, `promptCapabilities.image`, and `_meta.antigravity.systemPrompt.append`. |
| Models | `session/new` returns them: `gemini-4-neon-{low,medium,high,xhigh}`, `gemini-4-carbon-{low,medium,high}`. |
| System prompt | `_meta.antigravity.systemPrompt.append` on `session/new` / `session/load` is obeyed, including after a load in a new process. |
| MCP | An `http` server's `headers` reach it verbatim (`Authorization: Bearer …` and a custom header). Its client opens with `server/discover` (protocol 2026-07-28) and falls back to `initialize` (2025-11-25). |
| Events | `session/update` kinds: `agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update` (`pending` → `in_progress` → `completed`, carrying `name`, `args`, `rawInput`, and on completion `rawOutput` + `content`), `usage_update` (`used` / `size` = 1,048,576), `session_info_update` (`title`), `available_commands_update`, and on load `user_message_chunk`. `session/prompt` answers `{stopReason, usage}` with input, output, cached-read, thought and total tokens. |
| Shell | Tool `run_command`, the command in `args.CommandLine`. Its output is `rawOutput.output`, prefixed `Command exited with code N.\n\nCommand output:\n`, with CRLF line ends. |
| Web search | Tool `search_web` (`kind: search`, title `"<query>" on Web`). |
| Permissions | Without `--dangerously-skip-permissions`, a tool call that needs one arrives as a `session/request_permission` request carrying the whole tool call and two options, `allow` (`allow_once`) and `deny` (`reject_once`). |
| Its own question tool | `ask_question` never reaches the client. The call stays `pending`, the turn ends `end_turn`, and the **next** `session/prompt` is taken as the answer. |
| Steering | A `session/prompt` sent during a turn joins it: the first call returns `end_turn` at once, and the model sees the new text — it finished what it was doing, then answered it. |
| Interrupt | `session/cancel` ends the turn with `stopReason: cancelled`. |
| Resume | `session/load` in a new process replays the history as updates and continues; the session remembered a word told to it in the first process. |
| Its own commands | `available_commands_update` lists `/goal`, `/schedule`, `/teamwork`, `/browser`, `/plan`, `/compact` and more. |

Terms (Google's FAQ): wrapping the unmodified CLI headless or over ACP is
permitted; pooling one entitlement across users is not. Octopus credentials
are per account already, so every account signs in with its own Google login
and nothing here shares one.

## 2. The transport: ACP in the engine

`HarnessRun` today knows two stdin modes
([`inline-steering.md`](inline-steering.md) §6): the prompt in argv with stdin
closed (Codex), or JSON lines on an open stdin (Claude). ACP is a third:
**`StdinMode.ACP`**, a request/response conversation on stdin and stdout in
both directions.

- **`server/harness/acp.py`** — an `AcpClient`: JSON-RPC framing, request ids,
  awaiting responses, and a dispatcher for the requests the agent sends
  (`session/request_permission`, `fs/read_text_file`; anything else is
  answered `-32601`, never left hanging). It knows ACP, not Antigravity, so a
  second ACP agent reuses it unchanged.
- **The turn**: spawn `agy acp --gemini-dir <dir> --disable-telemetry`
  through `get_runtime().exec`, `initialize`, then `session/load` (when the
  Octopus session has a resume id) or `session/new`, then `session/prompt`.
  The ACP `sessionId` is the resume id Octopus stores, as Claude's session id
  and Codex's thread id are. The turn ends when `session/prompt` answers.
- **The process is held** between turns of the same session, as Claude's is,
  keyed by the same signature (`run.py`): a reused process skips `initialize`
  and the load. A changed signature — credential, connectors, system prompt,
  model — spawns afresh and loads.
- **Steering** is a second `session/prompt` on the held process (§1); its
  answer is not the turn's end — the first call's is not either. The turn ends
  when the *last* outstanding `session/prompt` answers.
- **Interrupt** is `session/cancel`; the process stays held.

## 3. The `antigravity` profile

One `RuntimeProfile` value in `server/harness/antigravity.py`, registered
beside the other two; nothing outside `server/harness/` names it.

- **Assembly.** `TurnContext.system_prompt` (persona, `octox` guide,
  connectors blurb, memory blurb, fork note — `assembly.compose_system_prompt`
  unchanged) goes in `_meta.antigravity.systemPrompt.append`.
  `injects_memory_prompt = True`: agy has no memory path override, so it gets
  the memory blurb Codex gets.
- **Connectors** are `http` MCP servers with an `Authorization` header — the
  per-session bearer goes in the header, not the URL, since agy passes headers
  (§1). `server/mcp_http.py` answers `server/discover` with method-not-found
  so agy falls back at once; a test pins that.
- **Events → `HarnessEvent`.** `agent_message_chunk` → text deltas;
  `agent_thought_chunk` → thinking; `tool_call` → tool use (id = `toolCallId`,
  name = `name`, input = `rawInput`); `tool_call_update` `completed` → tool
  result (text = `rawOutput.output` or `content`; `failed` → an error result);
  `usage_update` and the prompt's `usage` → the turn's usage;
  `session_info_update.title` → the session's suggested title.
  `available_commands_update` is dropped.
- **`shell_command`** recognises `run_command` and returns `args.CommandLine`,
  so `octox` cards work. The tool result a card reads is normalised by the
  profile: the `Command exited with code N … Command output:` header stripped
  and CRLF made LF — `octo_call` and the web half read what they read today.
- **`written_paths`** from the file tools' arguments. Their names are not yet
  observed (§7, step 1); until they are, this is not written.
- **Models** come from `session/new`; `RuntimeProfile.models` is the shortlist
  for `/model`. The model is set with `session/set_model` when it differs from
  the session's — confirmed in step 1, or the model goes on the command line.
- **Errors.** `auth_error_patterns` (no or expired token: `session/new` before
  sign-in answers `-32000`), quota and transient patterns, from frames
  captured in step 1.
- **`can_fork = True`** through `session/fork`, behind `fork_prepare` like
  Codex.

## 4. Permissions and tool policy

Octopus agents run without per-tool prompts today: Claude with
`--dangerously-skip-permissions` and `--disallowedTools`, Codex with its own
equivalent. agy gets the same *outcome* by answering the requests instead of
skipping them: `session/request_permission` is answered `allow` unless the
tool is in the agent's `tool_deny` (or outside a non-empty `tool_allow`), then
`deny`. That is the same policy, and it holds even for a tool agy adds later,
because the answer is computed per call rather than baked into flags.

## 5. Questions, and agy's own features

- **Asking the person** is `octox ask`, as on the other CLIs; the guide
  already says so. agy's own `ask_question` cannot be switched off, and it ends
  the turn with the call pending (§1). The profile maps that to Octopus's
  question: the form shows `args.questions`, and the person's choice is sent
  as the next `session/prompt` — exactly the answer-as-turn path `octox ask`
  uses, so nothing new is built for it.
- **`/goal`, `/schedule`, `/teamwork` and the rest** run only when a prompt
  starts with them. A message Octopus sends starts with whatever the person
  typed, and Octopus's own slash commands are handled before a turn starts,
  so only a command Octopus does not know reaches agy. Its `/schedule` is
  session-local and dies with the process; the guide's schedule section is
  what an agent is told to use.

## 6. Credentials and sign-in

- **`credential_style = "home_dir"`**: a credential is a `--gemini-dir`
  directory in the owner's runtime, created and removed through the runtime's
  file ops, like a Codex home.
- **`LoginDriver`, `LoginMethod.oauth_redirect`**, process-backed:
  `start` runs `agy acp --login --gemini-dir <new dir>` through
  `get_runtime().exec`, reads the URL from its output and returns it;
  `submit_code` writes the pasted code (or landing URL) to its stdin and waits
  for `Logged in as <email>`, which becomes the credential's label;
  `cancel` stops the process and removes the directory; `cleanup_credential`
  removes it on delete. Re-auth runs the same login into the existing
  directory.
- **The routes.** `POST /api/credentials/oauth/start` already resolves the
  driver through `get_harness(backend).login`, but the complete route
  resolves Claude's driver by name (`credentials.py`, `_login_driver(
  BackendKind.claude_code.value)`), and `BackendKind` has two members. The
  complete route resolves the driver the login was *started* with (the login
  id carries it), `BackendKind` gains `antigravity`, and the pasted label is
  optional for a driver that learns one (agy's `Logged in as <email>`). The
  Harness page and the agent form's backend picker list `antigravity` from
  `available_backends()`.
- **The binary** is installed in the Docker image from Google's update
  manifest at a pinned version, its sha512 checked in the build, like the
  pinned npm CLIs; `health.py` reports its version on the Harness page.

## 7. Order of work

1. **Capture what is not yet seen**, on the signed-in sandbox credential, into
   recorded frames the hermetic tests replay: the file-edit tools' names and
   arguments, `session/set_model`, an expired-token and a quota error, a
   failed tool call, `session/fork`, and the `/teamwork` sub-agent frames.
2. **`acp.py` and `StdinMode.ACP`** in the engine, with the held process,
   steering, interrupt and the request dispatcher; hermetic tests against a
   scripted ACP peer built from the recorded frames.
3. **The `antigravity` profile**: assembly, event mapping, `shell_command`
   and result normalisation, `written_paths`, models, errors, fork, the
   `ask_question` mapping, the permission policy.
4. **Credentials and sign-in**: the login driver, per-credential directories,
   the image install, the Harness page.
5. **Every tier**: hermetic (the scripted peer, the conformance of the event
   mapping, `octox` cards from `run_command`, policy answers), a `real_agy`
   marker with real-CLI cases beside `real_claude` / `real_codex` (a turn,
   resume, steering, `octox` from the shell, a connector call, sign-in state),
   and `@llm` e2e for a chat turn and the sign-in form. The real tier signs in
   with the sandbox credential through a `with-agy-home` wrapper, as
   `with-codex-home` does for Codex.

## 8. Tests

Hermetic first: a fake `agy` (a Python script speaking ACP from the recorded
frames) lets every engine and profile path run without a model, including the
ones a real turn rarely shows — a tool call that fails, a cancelled turn, a
permission denied by policy, a session that will not load. The real tier
proves the frames are still true of the current agy.

## 9. Security

- The token never leaves its directory: no route returns it, and the login
  driver reads only the URL and the `Logged in as` line from the process.
- The per-session connector bearer travels in a header to `127.0.0.1`, as
  Claude's does.
- A permission request agy sends for a tool the agent's policy denies is
  denied, whatever agy's own defaults say.

## 10. What this defers

- **Remote agents** (`--remote-agent`, Google-hosted execution). They run
  outside the tenant's runtime, which every Octopus turn is defined by
  ([`runtime-providers.md`](runtime-providers.md)); using them is a separate
  decision about where work may run.
- **API-key and Application Default Credentials sign-in.** The subscription
  login is the one asked for; a key is a second credential style, added when
  someone needs it.
