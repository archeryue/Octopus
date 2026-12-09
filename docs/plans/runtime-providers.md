# Runtime providers (`runtime-2.0`)

> **Status:** shipped — The execution layer is an interface (`runtime-2.0`): `LocalRuntime` is the default, a wire protocol carries it over the network, and providers live out of tree.

> The execution layer becomes an interface with two implementations — the
> local one Octopus has always had, and whatever the cloud version brings
> (the first being [Octopus-Runtime](https://github.com/archeryue/Octopus-Runtime)).
> `runtime-1.0` (§1–§10) made execution an interface; `runtime-2.0` (§12–§15)
> made every operation one a network can carry — a tenant's files and session
> history are reached through its runtime, a runtime can be offline, and the
> protocol has a wire form, a client (`RemoteRuntime`) and a reference server
> (`octopus runtime serve`) that the conformance suite runs against.

[`multi-tenancy.md`](multi-tenancy.md) §2 chose the lowest rung of isolation on
purpose, and recorded what replaces it: *"C — Container or VM per tenant — real
— **the cloud version**"*. §6 marked `users.extra_roots` as "a single-box
affordance the cloud version drops". This is that work, and it starts by naming
the seam rather than crossing it.

The whole of Octopus assumes one thing about execution: that a child process
runs on this box, in a directory this process can `open()`. That assumption is
not spread thin — it is concentrated in **seven call sites and one path
module**. Making it an interface is therefore a small, bounded refactor; what
is *not* small is everything that becomes possible afterwards, which is why
this document draws the line carefully and defers most of it.

---

## 1. What this is, and what it is not

**It is**: a `Runtime` interface, a `LocalRuntime` that is the default and is
byte-for-byte the behaviour Octopus has today, and a registry that picks one.

**It is not a sandbox.** `LocalRuntime` isolates nothing, exactly as today.
This change does not improve the trust boundary by itself; it makes a boundary
*possible* by giving a second implementation somewhere to exist.

**It is not a remote-execution feature.** No provider other than
`LocalRuntime` ships here. A one-implementation interface is a fiction that
leaks local assumptions, so the contract below is written against a second
implementation that is known but absent — and §10 holds the first version to a
pure refactor precisely so the fiction stays cheap if the second one changes
shape.

**Providers live outside this repository.** `LocalRuntime` is the only one that
ships in-tree, and that is the intended end state rather than a starting
condition: a provider is a separate project on its own release cadence, written
by someone who cannot read this codebase's private assumptions. Two consequences
run through everything below — the protocol is **versioned and stable**, not an
internal detail refactored at will, and the conformance suite (§10) is the
contract rather than the documentation. An interface whose only other
implementation lives next door would not need either, which is exactly why
designing for that case produces a worse interface.

**It does not fix the server-side gaps.** The ownership and fan-out holes in
[`multi-tenancy-gaps.md`](multi-tenancy-gaps.md) — the WebSocket acting on any
session, unchecked ids on write, the silent fall back to the operator's login —
live in the server, on the far side of this seam. A tenant in its own VM is
still reachable through them. They are a prerequisite for any provider that
hosts other people, not something a provider makes go away.

**It must never make the single-box install worse.** Octopus runs on your own
laptop against your own subscription; that is the product. `LocalRuntime` is a
first-class implementation and the default, not a degraded fallback. Any
contract clause that is awkward for local execution is a bug in the contract.

Concretely, three rules hold for every version of the protocol:

* **Octopus alone runs every feature.** With `LocalRuntime` and nothing else
  installed — no provider package, no cluster, no VM — every feature works:
  turns, background tasks, Applications and their backends, `/rewind`, fork,
  research, schedules, accounts. `LocalRuntime` implements the *whole*
  protocol on this box's processes and filesystem; what it does not provide is
  isolation between accounts, and it says so (`multi-tenancy.md` §2, level A).
* **Every protocol addition lands in `LocalRuntime` in the same change.** File
  operations (§9, §12), an `ensure` that can report a runtime offline (§13),
  session history kept in the runtime (§14) — each of these landed with
  `LocalRuntime` implementing it and Octopus's own suites passing on it. A method
  that only a remote provider implements is a feature the single-box install
  silently lacks.
* **The conformance suite has two tiers.** *Functional* cases — exec shapes,
  signalling, ports, callbacks, the base-environment rule, confinement,
  state surviving `release` — bind every provider, `LocalRuntime` included.
  *Isolation* cases — one tenant cannot read another's files, processes or
  network — bind only a provider that claims isolation. `LocalRuntime` claims
  none, so it is held to the first tier in full and is not a failure of the
  second.

---

## 2. The seam, as it actually exists

Seven places spawn a process. They are four shapes:

| Call site | Shape | Lifetime | What it needs |
|---|---|---|---|
| `harness/run.py:304` | streaming | one turn — or **held** across turns | **bidirectional stdin**, stdout line limit, process-group kill |
| `harness/harness.py:201` | one-shot | single | stdin `DEVNULL` — `codex exec` must get EOF, not block |
| `bg_tasks.py:244` | shell | **outlives the turn** | `/bin/sh -c`, `start_new_session`, group SIGTERM |
| `app_backends.py:304` | service | **until idle** | **port + readiness + reverse proxy**, group signal, log tail |
| `app_backends.py:220` | one-shot | single | `install.sh`, same dir |
| `fork_helpers.py:73` | one-shot | single | `git`, timeout |
| `codex_login.py:138` | interactive | single | device code / URL returned to the user |

Three of those four shapes are the same primitive with switches off: one-shot
is *no stdin, wait for exit*; the background task is *detached*. Only the
Application backend needs something genuinely extra, and it is not the process
— it is the port (§6).

The table is one direction of the seam: the server starting work in the
runtime. There is a second, and it is easy to miss because today both ends are
the same machine — **work in the runtime calling the server back**. Every
in-turn tool call does it, and so does every Application backend that talks to
an agent. §7 is that direction.

The streaming row's lifetime needs its footnote. A CLI process is not always
one turn: `sessions/processes.py` keeps it **held** between turns — reused for
the next one, reaped when idle, capped by an LRU. A held process is an
`Execution` that nobody is currently reading, and it matters to `release()`
(§3): a tenant with a held process is not idle.

`tunnel.py:59` also spawns a process and is **not** on this list. It is
`cloudflared`, the site's own public endpoint. It belongs to the box Octopus
runs on, not to any tenant, and it stays a plain subprocess. The test for
"does this go through a Runtime" is *whose work is it* — a tenant's, or the
install's.

---

## 3. Granularity: one Runtime per tenant

A Runtime is **per account**, created on demand and released when the account
goes idle. Every one of that account's sessions, background tasks and
Application backends runs inside it.

The alternative — one per session — was rejected. It is the shape that makes a
cold start sit on the critical path of opening a chat, and it has no good
answer for an Application backend, which belongs to an *account* and outlives
every session that touched it.

What per-tenant costs is stated rather than smoothed over: **an account's own
sessions are not isolated from each other.** An agent that fills the disk or
exhausts memory takes down that account's other sessions *and its running
Applications*. The answer is cgroup limits and quotas inside the tenant's
runtime, not a second runtime per session — and it is strictly better than
today, where the same blast radius covers **every** account on the box
(`multi-tenancy.md` §2, row A).

**When a runtime starts and stops** is the server's decision, not the
provider's, and it is made from facts the server already has:

* `ensure(tenant)` is called before **every** `exec` for that tenant — an
  interactive turn, a scheduled fire, a delegation child, a background task,
  an Application backend, a `/rewind`'s `git`. It is idempotent, so calling it
  always is cheaper than knowing whether to. A scheduled fire for a tenant whose
  runtime is released is exactly the case it exists for.
* `release(tenant)` is called only when the tenant has **nothing left
  running**: no turn in flight, no held CLI process (§2), no detached
  background task, no Application backend. The existing reapers already decide
  each of those — the held-process idle reaper, the background task's exit, the
  Application backend's idle stop — so `release()` hangs off the last of them,
  after a grace period, rather than off a timer of its own.
* `release()` with something still running is a server bug. The contract does
  not ask a provider to guess whether to kill it.

`LocalRuntime.ensure()` and `release()` are no-ops. The box is already there.

---

## 4. The interface

As `runtime-1.0` defined it in `server/runtime/base.py`. `runtime-2.0` (§12)
keeps all of it — `confine` became `async`, which is what made it a new
version — and adds files (§12), offline (§13), history (§14) and `start` /
`close`:

```python
class Runtime(Protocol):
    name: str

    # Lifecycle — per tenant, idempotent. Called by the server (§3).
    async def ensure(self, tenant: TenantId) -> None: ...
    async def release(self, tenant: TenantId) -> None: ...

    # Execution — one primitive, all seven call sites.
    async def exec(self, spec: ExecSpec) -> Execution: ...

    # Network, server → runtime — Applications, and only Applications (§6).
    async def expose(self, tenant: TenantId) -> Exposed: ...   # (port, dial)

    # Network, runtime → server — the base URL work in this tenant's runtime
    # uses to reach this server: MCP tools, the Application agent API (§7).
    # Synchronous: it is read while argv and env are assembled, and a provider
    # knows its own topology without asking anyone.
    def callback_base(self, tenant: TenantId) -> str: ...

    # Paths — the tenant's directories, as the runtime sees them (§8, §9).
    def paths(self, tenant: TenantId) -> UserPaths: ...
    def confine(self, requested: str | None, tenant: TenantId, *,
                extra_roots: list[str] | None = None) -> str: ...
```

```python
@dataclass(frozen=True)
class ExecSpec:
    tenant: TenantId               # an account id, or None for the install itself
    argv: Sequence[str]
    env: Mapping[str, str]         # what this execution adds — see below
    base: Literal["agent", "minimal"] = "agent"  # the runtime's base env under it
    cwd: str | None = None
    stdin: Literal["devnull", "pipe", "inherit"] = "devnull"
    stderr: Literal["pipe", "stdout"] = "pipe"   # "stdout" = one merged log stream
    process_group: bool = True     # own group: signalled as a unit, survives its caller
    line_limit: int | None = None  # stdout reader's max line, as today
    hints: Mapping[str, str] = {}  # provider-specific; LocalRuntime ignores them

class Execution(Protocol):
    stdin: AsyncWriter | None      # write / drain / close / is_closing
    stdout: AsyncReader | None     # readline / read / async for
    stderr: AsyncReader | None     # None when merged
    returncode: int | None
    async def wait(self) -> int: ...
    async def communicate(self) -> tuple[bytes, bytes]: ...
    def signal(self, sig: int, *, group: bool = True) -> bool: ...
```

Three shapes are the call sites', kept rather than tidied: `stdin="inherit"`
(the two Application scripts have always spawned that way; under systemd it is
`/dev/null`), `stderr="stdout"` (install.sh, start.sh and `codex login` pump one
ordered log), and `process_group=False` (`git`, a short child killed directly on
timeout). `signal` is synchronous and best-effort — it returns once the signal
is on its way, swallows the already-exited race, and is True only when a group
signal was sent — because every caller uses it from a teardown path that must
not itself block. `communicate` is on the protocol because "read both pipes to
EOF, then wait" is the one shape that cannot deadlock on a full pipe, and two
call sites need it.

The server never holds a bare provider: `get_runtime()` returns it wrapped in
`ManagedRuntime` (`registry.py`), which owns §3's decisions — `ensure` before
every `exec`, and `release` once every execution it handed out has been awaited
to the end and `runtime_release_grace_seconds` has passed with nothing new. The
provider is chosen by `runtime_provider`: `local`, or `package.module:Class`.

**The base environment is the runtime's; `env` is what Octopus adds.** A
child's environment is a base the runtime supplies, with `ExecSpec.env` laid
over it (`env` wins). The server's own environment is never sent: for any
provider but `LocalRuntime` it is the operator's — `OCTOPUS_AUTH_TOKEN`, the
master-key path, `GH_TOKEN`, an `ANTHROPIC_API_KEY`, every secret the service
was started with — and on another tenant's VM that would be the operator's keys
shipped to a customer. A remote provider's base comes from the machine the work
runs on, which is where `PATH`, `HOME` and the toolchain actually are.

Two bases, chosen per execution with `base`:

| `base` | For | `LocalRuntime` gives |
|---|---|---|
| `agent` (default) | a model CLI and everything it runs; `bg_run`; `git`; `codex login` | `child_env.agent_env(os.environ)`: the operator's shell minus `OCTOPUS_*` |
| `minimal` | code the operator did not write: an Application's `install.sh` / `start.sh` | `PATH`, `HOME`, `LANG` from the server's environment, with fallbacks |

`agent` passes the operator's shell through on purpose: an agent works in it,
and its tools need the operator's `PATH`, proxies, locale, toolchains and the
CLIs' own variables (`ANTHROPIC_*`, `CLAUDE_*`, `CODEX_*`). An allowlist would
have to guess every one of those and break the first agent whose tool needed a
variable nobody listed — so on one box nothing changes, and `OCTOPUS_*` (the
server's configuration, by `env_prefix`) is what is withheld. `minimal` is
today's `app_backends.script_env` allowlist, with its values now taken from the
runtime's base instead of read off the server's process.

Either way, **no `OCTOPUS_*` variable from the server's environment is in any
base**. Octopus's own variables reach a child only through `env`, named by the
caller: the tenant's credential (its Claude token, its `CODEX_HOME`), its MCP
bearer, its paths, an Application's scoped `OCTOPUS_APP_TOKEN` and the
`callback_base()` URL. Nothing in `env` belongs to the install or to another
tenant.

This replaces an earlier rule — "`env` is the complete environment, and
inheritance is the caller's explicit act" — that would have had every caller
pass `{**os.environ, ...}` and later swap it for an allowlist. That holds for a
remote provider and breaks the single box; this holds for both. It is decided
before `runtime-1.0` is published, so it is not a protocol revision.

Two deliberate omissions.

**No `pid`.** A pid is meaningless to a caller that is not in the same pid
namespace, and every current use of it is really "signal this process and its
children" — which is `signal(group=True)`. Exposing a pid would let a local
assumption back in through the one door the interface closes.

**No timeout.** `fork_helpers` wraps `communicate()` in `wait_for`; that is the
caller's policy and it composes fine over `wait()`. A timeout in the contract
would have to specify what it does to the process on expiry, and every provider
would answer differently.

---

## 5. Login is interactive, and that is a contract question

`codex_login.py` runs `codex login`, reads a device code or URL from its
output, and shows it to the user. It fits `exec` exactly — streaming stdout,
no stdin — so it needs nothing new.

What it does need is stated here so a second provider cannot get it wrong: the
credential the CLI writes lands **inside the runtime**, under
`paths(tenant).codex_home` (Antigravity's, `agy acp --login`, under
`paths(tenant).antigravity_home` — that one also reads the pasted code from
stdin, which `exec` already carries). It is not copied back out, and the
server never holds it. A provider whose filesystem does not persist across `release()` will
log the user out every time the tenant goes idle, which is a provider bug, not
a login bug.

The same is true of the CLIs' **own state**, not only their credentials.
Claude Code keeps its configuration and its session transcripts under
`~/.claude` (`projects/<cwd-slug>/<session>.jsonl`, the files `--resume` reads);
Codex keeps its rollouts under `CODEX_HOME/sessions`. Under `LocalRuntime` that
is the host's `~/.claude`, shared by every account — the accepted level-A
exposure. Under a per-tenant runtime it is that tenant's home directory, which
is an improvement nobody has to build: it falls out of the CLI running there.
It also means the server can no longer reach those files with `Path` — see the
fork rows in §9.

---

## 6. Ports are where a naive interface breaks

`app_backends._free_port()` binds `127.0.0.1:0` **in the server process**,
reads the port number, closes the socket, and hands the number to the child.
Its own docstring is honest about the race:

> There is an unavoidable gap between closing this socket and the child binding
> it.

That trick works only because the server and the child share a network
namespace. The moment they do not, it allocates a port on the wrong machine.

So port allocation moves to the provider, and the proxy gets an address rather
than a number:

```python
@dataclass(frozen=True)
class Exposed:
    port: int        # what the child binds, inside the runtime
    dial: str        # what routers/applications.py connects to, from the server
```

For `LocalRuntime` these are the same loopback port and the behaviour — race
included — is unchanged. For anything else, `dial` is how the reverse proxy
reaches in, and the provider owns the mapping.

This is the one place where the interface is shaped by a provider that does not
exist yet. It is worth it: a port number is exactly the kind of local
assumption that compiles fine and fails in production.

---

## 7. The other direction: the runtime calls the server back

Ports are the server reaching *in*. The reverse is just as load-bearing and
just as invisible on one box: work inside the runtime reaching *out* to this
server, at an address the server handed it. Today that address is always
loopback, and there are exactly these places that hand it out:

| Call site | Who calls back | Address today |
|---|---|---|
| `harness/assembly.py` `_http_entries` | the CLI, for every MCP tool (Claude `--mcp-config`, Codex `-c mcp_servers.*`) | `http://127.0.0.1:{port}/mcp/<ns>/mcp` |
| `app_backends.py:108` | an Application backend, via `OCTOPUS_AGENT_API` | `http://127.0.0.1:{port}/apps/{id}/agent` |
| `harness/assembly.py` `build_callback_env` | the stdio sidecars — tests only since B1 | `OCTOPUS_API_BASE` |

Under any provider but `LocalRuntime`, `127.0.0.1` inside the runtime is the
runtime itself: every tool call in every turn fails, and every Application that
talks to an agent fails, the moment the first remote provider is switched on.

So the address comes from the provider: `callback_base(tenant)` returns the
base URL that work in *that tenant's* runtime uses to reach the server, and the
three sites above build from it instead of from `settings.port`.
`LocalRuntime` returns `http://127.0.0.1:{port}` — today's value, so the
refactor stays pure. A remote provider returns whatever its network gives it: a
private address, a per-tenant gateway, a tunnel.

What is **not** on the list matters as much. The in-process MCP tool bodies
call their own REST routes through `mcp_servers/_host.api_base()`. They run in
the server, not the runtime, so loopback is correct for them and stays.

Two requirements follow, and both belong to the server, not the provider:

* **The endpoint authenticates every call by bearer, never by where it came
  from.** Once the server is reachable from tenant runtimes, "the request came
  from inside" means "the request came from a tenant". Every callback already
  carries one — the MCP scope bearer, the Application's scoped token — and
  those are the only thing that may be trusted. `multi-tenancy-gaps.md` §7.3's
  expiry on MCP bearers stops being hardening here and becomes required: the
  bearer now sits in a process the tenant controls.
* **A provider may narrow reachability, but may not be relied on to.** A
  gateway that only lets tenant A's runtime reach tenant A's routes is welcome
  defence in depth. The bearer check is the boundary, so the conformance suite
  does not test it as one.

## 8. `confine()` becomes a provider responsibility

Today `confine()` is a pure function over host paths, and it is the security
boundary for `working_dir` (`multi-tenancy.md` §6). It cannot stay pure.

In a per-tenant runtime, confinement is *structural* — the runtime only has
that tenant's filesystem, so "inside my workspace" is not a check, it is a
property. `LocalRuntime.confine()` keeps today's logic verbatim, symlink
resolution and all. A VM-backed provider's answer is much simpler and much
stronger.

The hazard is the obvious one: **moving a security check behind an interface
means a provider can implement it wrong and nothing notices.** Two things
mitigate it, and both are requirements, not suggestions:

* `confine()` keeps its contract — *return an absolute path the tenant may use,
  or raise `WorkspaceError`* — and the 400-mapping handler stays where it is.
* The conformance suite (§10) runs the same confinement cases against every
  provider, including `..`, symlinks that escape, and a path that does not
  exist yet.

`users.extra_roots` is already marked in `multi-tenancy.md` §6 as a single-box
affordance the cloud version drops. It becomes exactly that: `LocalRuntime`
honours it, and a provider is free to ignore it.

---

## 9. Files: deferred in `runtime-1.0`, on the interface in `runtime-2.0`

`runtime-1.0` left file access off the interface on purpose: designing
primitives against one implementation is guessing, and every call site was
correct as written while the server and the runtime shared a disk. The list of
those call sites was the argument — `file_viewer.py`, `attachments.py`,
`agent_memory.py`, `large_prompts.py`, `applications.py`, and the two
harnesses' fork copies — and it was also the work `runtime-2.0` did: every one
of them now reaches the tenant's files through the runtime (§12).

Moving them found five bugs the shared disk had been hiding, all fixed in the
same change because each was a path into another account's files or out of
the runtime:

1. **Uploads and prompt spills were the install's, not the account's.**
   `attachments.py` and `large_prompts.py` wrote under the install-wide
   directories, so every account's files were in one place. They are under
   `paths(owner)` now, and `bootstrap.move_files_to_owners` moves an existing
   install's (at bootstrap, and at every start for an install that gained
   accounts before the fix).
2. **Codex sign-ins were the install's.** `codex_login` put every account's
   `CODEX_HOME` under the shared `codex` directory; it is `paths(owner).codex_home`
   now, moved the same way, with the credential row re-pointed. A failed or
   cancelled *re*-authorization also used to delete the credential's home — the
   sign-in the user was trying to renew; it is kept now.
3. **Deleting an account's application left its files.** The delete guard
   compared the app directory against the install's applications root, which no
   account's app is under, so it refused every one. It compares against the
   owner's root.
4. **A one-shot without a working directory ran in the server's cwd.** It runs
   in the tenant's workspace (`harness.run.oneshot_cwd`).
5. **Symlink checks ran on the server's disk.** Extra-root validation, the file
   viewer, `/showme`, the application static route, the fork revert preflight
   and a delegation's flagged files all resolved paths with `os.path.realpath`
   here. They ask the runtime (`realpath`), which is where the links are.

The fork copies became runtime steps (§10, step 9) by being written against
these operations rather than as a separate `exec`: a copy is `copy`, a
transcript rewrite is `read_file` + `write_file`, and finding a rollout is
`glob` — no step of a fork touches the server's disk any more.

---

## 10. Order of work

1. **`server/runtime/` with `base.py` + `local.py` + `registry.py`.**
   `LocalRuntime` is a *pure refactor*: the current code moves, nothing
   changes. The test suite must pass unmodified — that is the acceptance
   criterion, not a nice-to-have.
2. **Route the seven call sites through `exec()`.** One at a time, each with
   its existing tests. `tunnel.py` is explicitly untouched. Each caller passes
   only what it adds, and its `base` (§4): the sites that built
   `os.environ.copy()` plus overrides pass the overrides with `base="agent"`,
   and the Application scripts pass theirs with `base="minimal"`. What reaches
   the child on one box is unchanged — `agent_env(os.environ)` is what those
   sites already passed on `main`.
3. **`expose()` for Application backends** (§6), replacing `_free_port()` at
   its one call site.
4. **`callback_base()` at the three sites that hand the server's address to
   the runtime** (§7). `LocalRuntime` returns today's loopback URL.
5. **`confine()` and `paths()` onto the interface** (§8), keeping the current
   implementation as `LocalRuntime`'s.
6. **`ensure()` / `release()` wired to the server's lifecycle** (§3):
   `ensure` before every `exec`, `release` from the last of the existing
   reapers. No-ops locally, so no behaviour change — but the wiring is what a
   second provider will exercise first, so it is tested now with a fake
   provider that records the calls.
7. **A provider conformance suite**, published for out-of-tree use. Same cases,
   any implementation:
   * exec shapes — streaming with stdin, one-shot with EOF, detached;
     process-group signalling; a detached execution surviving its caller;
   * a held `Execution` left unread and resumed (§2);
   * confinement — `..`, a symlink that escapes, a path that does not exist yet;
   * port round-trip: a child binds `expose().port`, the server dials
     `expose().dial`;
   * **callback round-trip**: a child in the runtime reaches
     `callback_base()` and gets the server's answer;
   * **environment**: `ExecSpec.env` reaches the child and wins over the base;
     an `OCTOPUS_*` variable set in the server process is absent under both
     bases; under `minimal`, nothing beyond the minimal set and `env`;
     *(isolation tier only)* any other variable set in the server process is
     absent too — the base is the runtime's machine's, not the server's;
   * state persistence: a file written under `paths(tenant)` survives
     `release()` then `ensure()` (§5 — the logged-out-on-idle bug).

   Since providers ship from other repositories on other schedules, this is
   the only thing that can tell one whether it still conforms — it is the
   contract, not a test folder.

Steps 1–6 are individually revertible and ship no behaviour change.

**Status (2026-10-11):** steps 1–7 are implemented on `runtime-provider` —
`server/runtime/` (`base`, `local`, `registry`, `conformance`), every spawn
site routed through `exec()` with its owning tenant, `expose()` and
`callback_base()` at their sites, `confine()` / `paths()` behind the interface,
and the lifecycle tested against a recording provider (`tests/test_runtime.py`).
The conformance suite is `server/runtime/conformance.py`, framework-free so an
out-of-tree provider runs it under its own runner; `LocalRuntime` passes it
both bare and wrapped. Step 8 is superseded and step 9 is done (below).
§4's base-environment rule (decided 2026-11-28) landed with the rebase onto
`main` (2026-11-30): `ExecSpec.base`, `LocalRuntime`'s two bases
(`local.base_env`), every caller passing only its additions, and the
conformance environment cases — functional (`environment_is_laid_over_the_base`,
`no_server_configuration_in_any_base`, `minimal_base_is_minimal`) and the first
isolation-tier case (`agent_base_is_the_runtimes_own`, held only by a target
with `isolated=True`).

Two steps were planned to change behaviour, and are listed separately because they are
fixes rather than refactors — each ships on its own, with its own tests, after
the refactor has landed:

8. ~~The environment allowlist.~~ **Superseded (2026-11-28)** by §4's base
   environment. Its goal — the operator's `OCTOPUS_AUTH_TOKEN` and master-key
   path stop reaching agents on the single box, `multi-tenancy-gaps.md` §7.6's
   hardening item — was met on `main` by `child_env.agent_env()`, which is now
   `LocalRuntime`'s `agent` base; for a remote provider the server's
   environment never leaves the server at all. An allowlist would have broken
   agent tooling on the single box for no gain.
9. ~~Fork as a runtime step.~~ **Done (2026-11-30)**, as part of
   `runtime-2.0` rather than as an `exec`: the full-copy fork's transcript copy,
   its rollout lookup and its cleanup are the runtime's file operations (§9,
   §12), so a remote provider forks with no fork-specific code. The CLI's
   config directory is the runtime's (`getenv("CLAUDE_CONFIG_DIR")`, else
   `home()/.claude`), not the server's.

A note on the protocol's status once step 5 lands: it is published surface. The
in-tree freedom to rename a method because it reads better ends there, and a
breaking change needs a version, not a commit.

---

## 11. What this defers

* **Every provider except `LocalRuntime`.** Including the one this is for. And
  before the first one that hosts *other people* goes live, the server-side
  gaps in `multi-tenancy-gaps.md` (§1) must be closed — a VM per tenant does
  not stop one tenant acting on another's session through the server.
* **Isolation between an account's own sessions** (§3) — cgroups and quotas
  inside a tenant runtime, once there is a runtime that can enforce them.
* **Multi-host scheduling.** `ensure(tenant)` says nothing about *where*, and
  deliberately: a provider that spans machines owns placement, and an interface
  that tried to express it would be guessing.
* **Moving `tunnel.py`.** It is the install's, not a tenant's (§2).
* **Resolving the CLI binary inside the runtime.** `prepare_spawn` finds
  `claude` / `codex` with the server's `PATH` plus the per-user fallback dirs,
  and `augmented_path` builds the child's `PATH` from the server's — on one box
  that is the machine the CLI runs on, so `LocalRuntime` is exact. A remote
  provider needs the binary and its `node` found on *its* machine, which is a
  protocol question (a `which` on the interface, or a provider-owned argv
  rewrite) that only a second provider can shape. Until one exists, the argv a
  provider receives names the CLI by the absolute path it has on the server —
  which `octopus runtime serve` satisfies when the runtime box has the CLIs
  where the server has them, and which Octopus-Runtime's image is the first
  case to shape.
* **The rest of the per-tenant database.** Session history — the bulk of
  every account's data — is the runtime's since `runtime-2.0` (§14);
  sessions, agents, schedules and the ledger stay in the site database, which
  is what the site needs to answer a request without asking a runtime.
  Moving those too waits for `multi-tenancy.md` §11's trigger (tenants in
  their own containers, moved by copying a directory).
* **SSO.** Unrelated to execution, and separable: the key hierarchy does not
  touch it. `users.data_key()` unwraps a DEK the master key wrapped, and
  `set_password()` only rewrites `password_hash` — so an identity provider
  replaces `authenticate()` and leaves §4 of `multi-tenancy.md` alone.

---

## 12. `runtime-2.0`: every operation is one a network can carry

`runtime-1.0` was an interface with one implementation on the same box as
the server, and three of its assumptions only held there: `confine` was a
synchronous call, the tenant's files were the server's to `open()`, and the
tenant's conversations were rows in the server's database. `runtime-2.0`
removes all three. `confine` becoming `async` is the breaking change (every
provider's signature moves), so it is a new `PROTOCOL_VERSION`, and the rest
rides with it:

```python
    # Lifecycle of the provider itself: connect, disconnect.
    async def start(self) -> None: ...
    async def close(self) -> None: ...

    # Paths stay a pure function of the tenant; confinement does not.
    def paths(self, tenant: TenantId) -> UserPaths: ...
    async def confine(self, requested, tenant, *, extra_roots=None) -> str: ...

    # Files — on the runtime's disk, absolute paths only (§9).
    async def home(self, tenant) -> str: ...
    async def getenv(self, tenant, name) -> str | None: ...
    async def stat(self, tenant, path) -> FileStat | None: ...       # kind, size, mtime, mode
    async def realpath(self, tenant, path) -> str: ...
    async def read_file(self, tenant, path, *, offset=0, length=-1) -> bytes: ...
    async def write_file(self, tenant, path, data, *, mode=None) -> None: ...   # atomic
    async def append_file(self, tenant, path, data) -> None: ...
    async def list_dir(self, tenant, path) -> list[DirEntry]: ...
    async def glob(self, tenant, root, pattern) -> list[str]: ...
    async def make_dirs(self, tenant, path) -> None: ...
    async def remove(self, tenant, path, *, recursive=False) -> bool: ...
    async def copy(self, tenant, src, dst) -> None: ...             # links kept as links
    async def rename(self, tenant, src, dst) -> None: ...

    # Session history (§14).
    async def history_append(self, tenant, session_id, rows) -> None: ...
    async def history_read(self, tenant, session_id, *, max_seq=None, limit=0,
                           offset=0, newest_first=False) -> list[HistoryRow]: ...
    async def history_count / history_last / history_copy /
              history_set_attachments / history_delete / history_sessions /
              history_flush
```

**The errors are the builtin ones.** A missing file is `FileNotFoundError`, a
file where a directory was expected `NotADirectoryError`, a copy onto
something that exists `FileExistsError`, a relative path `ValueError` —
whatever the provider's own storage says, and whether or not a network is in
between (§15). A caller handles exactly what it handled when it called
`pathlib`, which is why moving the call sites changed almost no error paths.

**The shapes are the call sites'.** `write_file` is atomic because every
writer wanted that (a prompt spill read half-written is a model answering
half a message). `append_file` exists for one caller — an Application
backend's log, appended a line at a time — which `write_file`'s whole-file
replace cannot serve. `stat` carries the permission bits because "is
`start.sh` executable" is how an application declares a backend. `realpath`
exists because every containment check in the server resolved symlinks, and
a check against the server's disk says nothing about the runtime's (§9, bug 5).
`copy` keeps symlinks as links: a link out of a tree must not become a copy of
whatever it points at.

`ManagedRuntime` puts `ensure` in front of every file and history operation,
as it does in front of `exec`, and reschedules the tenant's release after —
reaching a tenant's files is using its runtime.

The conformance suite grew with the protocol: files (round trip, modes and
`executable`, appends, the builtin errors, the children's disk being the one
the operations see, listing and glob, copy/rename/remove, home and
environment, `realpath`) and history (round trip, last and sessions, copy and
delete, attachment updates, per-tenant separation, surviving `release`).

---

## 13. Offline

A remote runtime can be unreachable, and before `runtime-2.0` nothing in the
server could say so: an exec that failed was an `OSError` from a spawn site
that assumed the box was there. Now any operation may raise
`RuntimeOffline(reason)`, and every caller that a user is waiting on says it,
with the provider's reason, rather than failing obscurely:

| Where | What the user sees |
|---|---|
| a turn (`ensure` before anything is persisted; mid-turn) | an ephemeral `error` frame, code `runtime_offline`, never written to history — the prompt did not go anywhere |
| any REST route | `503 {"detail": <reason>, "code": "runtime_offline"}` (one handler in `main.py`) |
| a one-shot (`/schedule` parsing, `/showme`, research leaves) | `HarnessOneshotError("runtime_offline", reason)`, mapped to each feature's own message |
| `mcp__bg__run` | the task fails at once with "the workspace runtime is offline: …" |
| an Application backend | `failed`, with the reason as its error and in its log |
| `codex login` | 503, and the home made for the attempt is removed |

No caller retries on its own: whether and when the runtime comes back is the
provider's to say, and a server that retried would turn one clear message
into a hang. `LocalRuntime` is never offline — the box it would be reaching is
the one it runs on.

---

## 14. Session history is the runtime's

Every message of every conversation was a row in the site database's
`messages` table — the bulk of an account's data, in a file every account
shared. It is in the owner's runtime now (`server/db/history.py`): the
database methods keep their names and shapes (`append_message`,
`load_messages`, …), so no caller changed, but the rows are appended to and
read from `get_runtime().history_*` for the session's owner. `LocalRuntime`
keeps one SQLite file per tenant (`UserPaths.history`: `<users_root>/<id>/history.db`,
or `history_db_path` for the install), batched the way the shared table was
(32 rows or half a second; every read commits first). One file per account is
also the single box's first physical isolation between accounts: deleting an
account's directory deletes its conversations, and no query can reach across
two files by forgetting a `WHERE user_id`.

**The upgrade, and the way back.** The `messages` table is kept as the
rollback path:

* On the first start of this build every legacy row is copied to its owner's
  runtime, session by session (`migrate_history`), and the table is left as it
  was — the previous build still finds every conversation as of the upgrade.
  `history_migrated` records how far each session has been copied; a
  `pending_from_seq` set while a session is being appended makes a crash
  part-way safe (the next start deletes from there and appends again), so no
  row is ever there twice.
* `octopus history rollback` (server stopped) writes what this build added
  back into `messages`, recorded as already migrated, so a planned rollback
  loses nothing and the next upgrade moves nothing twice.
* An *unplanned* rollback — the pipeline swapping images back — loses only
  what the newer build wrote; what the older build writes in the meantime is
  migrated on the next upgrade, renumbered after what the newer build had.
* `octopus history drop-legacy` deletes the legacy copies once no rollback is
  wanted; a rollback after it needs `octopus history rollback` first, which
  then writes every row back.
* A passive copy (`deploy-pipeline.md` §7.2) never migrates: one taken before
  any migration reads `messages`.

Bootstrap adoption moves the install's conversations to the first account's
runtime (`move_history`: copied, verified by count, then deleted from the
source), as it moves the account's other files (§9).

---

## 15. The wire protocol

`server/runtime/wire.py` is the vocabulary, `remote.RemoteRuntime` the client
(`runtime_provider = "remote"`, `runtime_url`, `runtime_token`), and
`remote_server.RuntimeServer` the reference server — any `Runtime` on the
network; `octopus runtime serve` runs it around this box's `LocalRuntime`.
`tests/test_runtime_remote.py` holds `RemoteRuntime`, bare and managed, to the
*whole* conformance suite through a reference server in its own process: a
case that passes locally and fails there is a protocol bug, found before any
provider ships.

**Transport.** HTTP/1.1, every request carrying `Authorization: Bearer
<token>` (a wrong token is `401`, which the client reports as offline: the
server cannot use that runtime). The token is read from a file or the
environment, never argv. No WebSocket: an execution is a handful of plain
requests, which a proxy carries without configuration.

**Discovery.** `GET /v1/info` answers the protocol version (a client refuses a
server speaking another), the provider's name, and the layout: `paths` for the
install and as templates with `{tenant}` in place of the account id, and the
callback base the same way. `paths()` and `callback_base()` stay synchronous
and pure on the client, computed from those templates. A tenant id is
`[A-Za-z0-9_-]{1,64}` on both ends, so no tenant can name a directory outside
the layout. The layout is every `UserPaths` field; a field is added with a new
kind of tenant state (`antigravity_home`, 2026-12-09), and a client refuses at
connect a runtime whose layout lacks one it knows, naming it — the runtime is
the one to upgrade.

**Operations.** One `POST /v1/<op>` per operation, a JSON body
`{"tenant": …, <arguments>}`, answered `{"value": …}`. File contents are not
JSON: `GET /v1/files?tenant=&path=&offset=&length=` returns the bytes, `PUT
/v1/files?…&mode=` and `POST /v1/files/append?…` take them as the body.
History is `POST /v1/history/<op>`, rows as `HistoryRow`'s fields.

**Errors.** `{"error": <kind>, "message": …, "errno": …, "filename": …}` with a
status per kind (404 `FileNotFoundError`, 409 `FileExistsError` /
`IsADirectoryError` / `NotADirectoryError`, 403 `PermissionError` /
`WorkspaceError`, 400 `ValueError`, 503 `RuntimeOffline`). The client raises
the same class again. An error the protocol does not name is a provider bug:
`500`, raised on the client as `RuntimeError` rather than as a builtin a caller
might handle as expected. A request that cannot reach the server at all is
`RuntimeOffline`.

**Executions.** `POST /v1/exec` with the `ExecSpec`'s fields starts one and
answers its id; it then belongs to the server, not to the request — a
background task's process outlives the coroutine that started it. Its output
is `GET /v1/exec/<id>/output?after=<seq>`: one stream of frames, each a kind
byte, an 8-byte sequence number, a 4-byte length (big-endian) and the payload
— stdout data, stderr data, an EOF per stream, and the exit code. One stream
keeps stdout and stderr in the order they were read; the bound on frames in
flight lets TCP carry the backpressure, so a caller that stops reading stops
the child, as a full pipe did. The server keeps the last frames it sent, and a
client whose stream dropped reattaches with `after=` the last sequence number
it read and loses nothing; one that cannot reattach ends the execution's
streams and `wait()` raises `RuntimeOffline`. `POST …/stdin` (bytes, in
order), `…/stdin/close` and `…/signal` (`{"sig", "group"}`) are the rest;
`DELETE /v1/exec/<id>` lets the server forget it once the exit has been read
(the server also forgets an exited execution after five minutes, and kills a
running one it is told to forget, since nothing could read it any more).
`signal` stays synchronous on the client, as the protocol allows: it queues
the request and answers what the server would.

**History is written behind.** A turn appends a row per event, and a round
trip per row would put the network's latency on every token. The client
batches appends per tenant (32 rows or half a second) and flushes before any
other history call for that tenant, so a reader always sees what was appended
before it. A flush that fails keeps its rows: the next call raises
`RuntimeOffline`, and nothing is dropped.

