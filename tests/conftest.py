"""Global test configuration — ensure tests use known default settings."""

import atexit
import http.server
import os
import shutil
import signal
import tempfile
import threading
import time
from pathlib import Path

import pytest

# Override env vars before any module imports Settings, so tests
# don't pick up values from the user's .env file.
os.environ["OCTOPUS_AUTH_TOKEN"] = "changeme"
# No CLI version probe or npm request from a lifespan the suite starts
# (harness-errors.md §5); tests/test_cli_health.py drives the check directly.
os.environ["OCTOPUS_HARNESS_HEALTH_INTERVAL_SECONDS"] = "0"
# A suite run from inside an Octopus turn inherits that turn's `octox` identity
# (octo-cli.md §7.4): a bearer for a session on a *live* install and its URL.
# No test may reach that install, so they go before anything can read them.
os.environ.pop("OCTO_TOKEN", None)
os.environ.pop("OCTO_API_BASE", None)

_PROC = Path("/proc")

# Isolate per-agent state (the canonical memory dir each agent gets) under a
# throwaway temp root, so creating agents in tests never litters the
# developer's real ~/.octopus/agents (docs/plans/memory.md). Set before any
# import of Settings; cleaned at process exit. Per-test fixtures may still
# point agents_dir at their own tmp_path — that just overrides this default.
_TEST_AGENTS_DIR = tempfile.mkdtemp(prefix="octopus-test-agents-")
os.environ["OCTOPUS_AGENTS_DIR"] = _TEST_AGENTS_DIR
atexit.register(lambda: shutil.rmtree(_TEST_AGENTS_DIR, ignore_errors=True))

# A wider MCP startup budget for the real-CLI tier than production needs.
# Those tests run the callback server, the turn engine and two or three live
# CLIs inside one process and one event loop, and each CLI opens a handshake per
# namespace on startup. Measured in isolation a handshake takes ~0.1 s, but
# under that pressure the CLI's default budget is occasionally missed, and the
# CLI then reports the namespace as `CONNECT_TIMEOUT` and drops its tools — a
# test failure that says "the model ignored the instruction" when the tool was
# never offered. Production serves from its own process; this is test pressure,
# so it is corrected here rather than in the product.
os.environ.setdefault("MCP_TIMEOUT", "30000")

# Real-CLI availability gates live in tests/cli_gate.py (imported by the
# *_real.py suites as `from tests.cli_gate import …`); they're not here because
# `import conftest` isn't reliably resolvable under pytest collection.


def _ppid(pid: int) -> int | None:
    """Parent pid from /proc/<pid>/stat — same trick the monitor sampler uses.

    The comm field can contain spaces and parentheses, so everything up to the
    last ')' is skipped rather than split on.
    """
    try:
        raw = (_PROC / str(pid) / "stat").read_text()
    except OSError:
        return None
    try:
        return int(raw[raw.rindex(")") + 1 :].split()[1])
    except (ValueError, IndexError):
        return None


def _surviving_cli_pids() -> list[int]:
    """Live `claude` / `codex` / `agy` processes descended from this pytest run.

    Ancestry is checked, not just the name: this box runs a production Octopus
    with CLIs of its own, and a test suite has no business killing those.
    """
    me = os.getpid()
    found: list[int] = []
    for entry in _PROC.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        argv0 = os.path.basename(cmdline.split("\0", 1)[0])
        if argv0 not in _MODEL_CLIS and "claude" not in cmdline and "codex" not in cmdline:
            continue
        cur: int | None = pid
        for _ in range(8):  # a CLI sits a couple of hops below us at most
            cur = _ppid(cur) if cur else None
            if cur is None or cur == 1:
                break
            if cur == me:
                found.append(pid)
                break
    return found


@pytest.fixture(autouse=True)
def _account_state_stays_in_tmp(tmp_path_factory, monkeypatch):
    """No test may write into a real install's state directory.

    Every directory setting defaults into `~/.octopus` — which, on a box that
    runs a deployed install with default paths, *is* that install's state.
    Two were found the hard way: `master_key_file`, which
    `crypto.master_key()` *creates* when it is missing, and `users_root`, under
    which `paths_for(user_id).ensure()` makes an account's directories — a
    plain `pytest` run left a 0600 key file and a `users/` tree in the deployed
    install's state directory.

    The rest are redirected for the same reason, before a test finds them:
    `attachments_dir` (uploads), `large_prompts_dir` (prompt spills),
    `codex_home_dir` / `antigravity_home_dir` (one home per Codex or
    Antigravity credential — a sign-in test would otherwise leave a login
    inside the deployed install), `skills_dir` (the skills library),
    `applications_dir`, `fork_dir` (a full-copy /fork's working-dir
    copy) and `history_db_path` (the install's session history, which
    LocalRuntime keeps in a file of its own — a test's transcript must not land
    in the developer's checkout or in the next test). `agents_dir` is redirected once, through the environment, at the
    top of this file.

    Pointed at a per-session tmp dir for every test. A test that cares about
    the value still sets its own afterwards; this only decides where the
    default lands.
    """
    from server.config import settings

    root = tmp_path_factory.mktemp("octopus-state")
    monkeypatch.setattr(settings, "master_key_file", str(root / "master.key"))
    monkeypatch.setattr(settings, "users_root", str(root / "users"))
    monkeypatch.setattr(settings, "attachments_dir", str(root / "attachments"))
    monkeypatch.setattr(settings, "large_prompts_dir", str(root / "large-prompts"))
    monkeypatch.setattr(settings, "codex_home_dir", str(root / "codex"))
    monkeypatch.setattr(settings, "antigravity_home_dir", str(root / "antigravity"))
    monkeypatch.setattr(settings, "skills_dir", str(root / "skills"))
    monkeypatch.setattr(settings, "applications_dir", str(root / "applications"))
    monkeypatch.setattr(settings, "fork_dir", str(root / "fork"))
    monkeypatch.setattr(settings, "history_db_path", str(root / "octopus-history.db"))


class _RefuseEverything(http.server.BaseHTTPRequestHandler):
    """Answers every request 401 at once."""

    def _refuse(self) -> None:
        body = b'{"detail":"test stand-in: nothing is served here"}'
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    def log_message(self, *args) -> None:  # quiet
        pass


@pytest.fixture(scope="session")
def _inert_api_port():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RefuseEverything)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()


@pytest.fixture(autouse=True)
def _api_port_is_never_the_deployed_install(_inert_api_port, monkeypatch):
    """`settings.port` is where a turn's MCP tools call back to. The suite runs
    in a shell that may carry a deployed install's `OCTOPUS_PORT` — this
    agent's own does — so every MCP URL a test built pointed at that install.

    It points at a stand-in that refuses everything instead, at once: a closed
    loopback port is no good here, because connecting to one on this box
    hangs for about two minutes rather than being refused. A test that needs
    real callbacks starts its own server and points `settings.port` at it
    (tests/callback_api.py), which overrides this.
    """
    from server.config import settings

    monkeypatch.setattr(settings, "port", _inert_api_port)


@pytest.fixture(autouse=True)
def _no_builtin_skills_unless_asked(request, monkeypatch):
    """The skills Octopus gives every Agent (platform-skills.md) are release
    content, and whether one is given depends on the machine: the browser
    skill only where a Chromium is. So by default a test sees none — what an
    Agent is given, listed or laid out is the test's own skills alone, on any
    box — and the tests about them say `@pytest.mark.builtin_skills`, a real
    turn being one (it should see what an Agent really gets)."""
    from server import bundled_skills

    bundled_skills.forget()
    if request.node.get_closest_marker("builtin_skills") or request.node.get_closest_marker("real"):
        yield
    else:
        monkeypatch.setattr(bundled_skills, "BUNDLED_SKILLS", ())
        yield
    bundled_skills.forget()


@pytest.fixture(autouse=True)
def _close_history_files():
    """LocalRuntime keeps each tenant's history file open (runtime-providers.md
    §14), and the runtime is a process-wide singleton while every test points
    the history at a directory of its own — so close them after each test, or
    the suite holds one open file per test that ever wrote a message."""
    yield
    from server.runtime import registry
    from server.runtime.local import LocalRuntime

    managed = registry._runtime
    if managed is not None and isinstance(managed.provider, LocalRuntime):
        managed.provider.close_now()


# By executable name; `antigravity` is what agy's release tarball calls the
# binary `agy` links to.
_MODEL_CLIS = {"claude", "codex", "agy", "antigravity"}


@pytest.fixture(autouse=True)
def _hermetic_tests_start_no_cli(request, monkeypatch):
    """A test without the `real` marker starts no model CLI. One did — a
    hermetic application test that let its build turn run spawned a real
    `claude`, which cost a model call on every run and outlived the test into
    the next one. Every process on this box starts through
    `LocalRuntime.exec` (runtime-providers.md §2) — a turn, a one-shot, a bg
    task, an Application script alike — so that is the one seam held: here it
    refuses a model CLI, and the test fails even if the code under test
    swallowed the refusal.

    Reaching that seam takes a turn a moment, so a test that begins one and
    ends first passes on a quick machine and fails on a loaded one (it stopped
    a release build on 2026-12-10). So a turn with nothing stubbed on its way to
    the CLI is refused where it begins, which does not depend on timing.
    """
    if request.node.get_closest_marker("real") is not None:
        yield
        return
    from server.runtime.local import LocalRuntime
    from server.session_manager import SessionManager

    attempts: list[tuple[str, ...]] = []
    real_exec = LocalRuntime.exec
    real_drive = SessionManager._drive_messages
    on_the_way = {
        name: getattr(SessionManager, name)
        for name in ("_consume_message", "send_message", "_run_backend")
    }

    async def no_turn():
        pass

    # Not `async`: it answers when the turn is begun, not when its task first runs.
    def drive(self, session_id, initial):
        if all(
            getattr(getattr(self, name), "__func__", None) is real
            for name, real in on_the_way.items()
        ):
            attempts.append(("a turn", initial.prompt[:60]))
            return no_turn()
        return real_drive(self, session_id, initial)

    async def guarded(self, spec):
        # A model CLI by its executable's name. The engine's own tests start
        # a stand-in (tests/_fixtures/fake_cli.py) through the same seam, and
        # that is exactly what they are for.
        if spec.argv and Path(spec.argv[0]).name in _MODEL_CLIS:
            attempts.append(tuple(spec.argv[:2]))
            raise RuntimeError("a hermetic test tried to start a model CLI")
        return await real_exec(self, spec)

    monkeypatch.setattr(LocalRuntime, "exec", guarded)
    monkeypatch.setattr(SessionManager, "_drive_messages", drive)
    yield
    assert attempts == [], (
        f"a hermetic test started a model {attempts} — stub the turn "
        "(start_message / _run_backend) or mark the test `real`"
    )


@pytest.fixture(autouse=True)
def _router_globals_do_not_outlive_a_test():
    """Router modules hold their database and schedule runner in module
    globals, wired at startup. Several fixtures assign them directly and never
    put them back, so the next test found a runner already shut down over a
    closed database — and only when run after them, which is the worst kind of
    failure to chase. Whatever a test sets, it is undone here.
    """
    from server.routers import schedules

    saved = (schedules._db, schedules._runner)
    yield
    schedules._db, schedules._runner = saved


@pytest.fixture(autouse=True)
def _instance_starts_undrained():
    """The drain flag lives on a process-wide singleton (`server.instance`),
    so a test that drains would leave every later test refusing new turns."""
    from server.instance import instance

    instance.reset()
    yield
    instance.reset()


@pytest.fixture(autouse=True)
def _accounts_start_empty():
    """Every test begins in the pre-accounts era.

    `deps._user_manager` and the cached "does this install have accounts"
    answer are module globals, so a test that creates an account would
    otherwise decide, for every test after it in the process, that the legacy
    `OCTOPUS_AUTH_TOKEN` no longer opens anything — and leave a manager bound
    to a database that has since been closed. Reset for the same reason
    `session_manager.sessions.clear()` appears everywhere: shared state that
    outlives a test is not state, it is a haunting.
    """
    from server import deps

    deps._user_manager = None
    deps.forget_accounts_exist()
    yield
    deps._user_manager = None
    deps.forget_accounts_exist()


@pytest.fixture(autouse=True)
def _no_cli_left_behind(request):
    """Release every CLI a real test started, whether or not it remembered to.

    A held `claude` is ~250 MB and lives until its manager is told to stop.
    Several of the `*_real.py` suites build their own `SessionManager` and never
    tell it, so the tier accumulated idle CLIs as it ran — which is how a suite
    where every test passes alone starts failing in a group: the box gets slow
    enough that a CLI's own MCP handshake times out, and the model then reports
    the tool as unavailable. (inline-steering.md §7 records the OOM this caused
    the first time.)

    Hermetic tests spawn nothing — `_hermetic_tests_start_no_cli` makes sure —
    so this only runs for the `real` marker.
    """
    yield
    if request.node.get_closest_marker("real") is None:
        return
    survivors = _surviving_cli_pids()
    for pid in survivors:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if not survivors:
        return
    time.sleep(0.3)
    for pid in _surviving_cli_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def pytest_runtest_setup(item):
    """Apply the real-CLI markers — at setup, deliberately not at import.

    The `*_real.py` suites used to compute their skip condition at module
    level (`pytestmark = pytest.mark.skipif(not claude_cli_works(), …)`, or
    a `HAS_CLAUDE = claude_cli_works()` constant). Because `claude_cli_works`
    probes by making a real `claude --print` call, that turned plain
    collection into something that invoked the model: `--collect-only` took
    16.44 s against 0.80 s for the hermetic tier, and `pytest --collect-only`
    is supposed to be free.

    Running the probe here instead means it fires only when a test carrying
    the marker is genuinely about to run — and never at all under
    `-m "not real"`, which deselects before setup.

    `cli_gate` is imported inside the function for the same reason: keep
    importing conftest side-effect-free. Both probes are `lru_cache`d there,
    so the cost is paid at most once per CLI per session no matter how many
    marked tests run.
    """
    from server.harness.run import _which_with_fallback
    from tests.cli_gate import agy_cli_works, claude_cli_works, codex_cli_works

    checks = (
        # marker         predicate                                    skip reason
        ("real_claude", claude_cli_works, "claude CLI unavailable or not signed in"),
        ("real_codex", codex_cli_works, "codex CLI unavailable or not signed in"),
        ("real_agy", agy_cli_works,
         "agy unavailable or AGY_TEST_HOME not signed in (run under with-agy-home)"),
        ("claude_bin", lambda: _which_with_fallback("claude") is not None,
         "claude CLI not installed"),
        ("codex_bin", lambda: _which_with_fallback("codex") is not None,
         "codex CLI not installed"),
    )
    for marker, is_available, reason in checks:
        if item.get_closest_marker(marker) and not is_available():
            import pytest

            pytest.skip(reason)


@pytest.fixture
def mcp_scope(monkeypatch):
    """Put a tool call in a session's scope, the way a real HTTP request does.

    The MCP namespaces are served in-process now rather than spawned per session
    (docs/plans/polish-2026-09.md §4 B1), so a tool's session no longer arrives
    as `OCTOPUS_SESSION_ID` in a process environment — one process serves every
    session, and the session comes from the verified scope of the request. Tests
    that used to `monkeypatch.setenv` establish a scope instead.

    `api_base` is redirected too, so a test can keep asserting against a stable
    fake host rather than whatever port `settings` happens to hold.
    """
    from server.mcp_identity import McpScope, reset_current_scope, set_current_scope
    from server.mcp_servers import _host

    state = {"session_id": "s1", "installation_id": None, "api_base": "http://x"}
    monkeypatch.setattr(_host, "api_base", lambda: state["api_base"])

    def _enter():
        return set_current_scope(
            McpScope(state["session_id"], state["installation_id"])
        )

    token = _enter()

    class Control:
        """Lets a test move the scope mid-test (e.g. to assert isolation)."""

        def set(self, session_id=None, installation_id=None, api_base=None):
            nonlocal token
            if session_id is not None:
                state["session_id"] = session_id
            if installation_id is not None:
                state["installation_id"] = installation_id
            if api_base is not None:
                state["api_base"] = api_base
            reset_current_scope(token)
            token = _enter()

        def clear(self):
            nonlocal token
            reset_current_scope(token)
            token = set_current_scope(None)

    yield Control()
    reset_current_scope(token)


def pytest_sessionfinish(session, exitstatus):
    """Stop every aiosqlite worker thread a test left running.

    Each `aiosqlite.Connection` runs its statements on a non-daemon thread
    that ends only when the connection is closed. A test that fails before its
    `db.close()` — inside `Database.initialize()`, say — leaves that thread
    alive, and the interpreter then waits for it forever after the summary is
    printed: the run reports its failures and never exits, until something
    kills it from outside. That cost a 30-minute timeout on 2026-12-08. The
    failure is still reported; this only lets the process end.
    """
    import gc

    import aiosqlite

    for obj in gc.get_objects():
        if isinstance(obj, aiosqlite.Connection) and obj._thread.is_alive():
            obj.stop()
