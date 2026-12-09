"""In-app Antigravity (Google) sign-in — `agy acp --login`
(antigravity-backend.md §6).

Claude's shape on the screen, Codex's on the disk. The person opens a Google
authorize URL and pastes back the code (or the whole URL of the page they
land on), as for Claude; but no token comes back to Octopus: `agy` exchanges
the code itself and keeps the token in the credential's own home
(`<home>/.gemini/antigravity-cli/antigravity-oauth-token`), as Codex keeps
`auth.json` in its CODEX_HOME. The credential *is* that directory.

So the login is a process held between two requests: `start` spawns it
against a fresh home and scrapes the URL it prints; `submit_code` writes the
code to its stdin and waits for it to exit. Nothing listens on localhost and
any browser works — the redirect lands on Google's page, which shows the code.
"""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import re
import signal
import uuid
from dataclasses import dataclass, field
from enum import Enum

from .aio import stopped_within
from .harness.antigravity import AGY_ENV, GEMINI_SUBDIR
from .harness.run import _which_with_fallback, augmented_path
from .runtime import ExecSpec, Execution, RuntimeOffline, TenantId, get_runtime

logger = logging.getLogger(__name__)

# A Google authorization code is good for minutes; past this the login is
# gone and the person starts again.
_LOGIN_TTL_SECONDS = 20 * 60
_SCRAPE_TIMEOUT_SECONDS = 30.0
# After the code: agy exchanges it with Google and exits.
_EXCHANGE_TIMEOUT_SECONDS = 60.0

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_AUTH_URL_RE = re.compile(r"https://accounts\.google\.com/\S+")
_LOGGED_IN_RE = re.compile(r"Logged in as (\S+?)\.?\s*$", re.MULTILINE)

# The file, under a credential's home, whose presence means the sign-in
# completed.
TOKEN_FILE = posixpath.join(GEMINI_SUBDIR, "antigravity-cli", "antigravity-oauth-token")


class AgyLoginState(str, Enum):
    starting = "starting"   # spawned, URL not printed yet
    pending = "pending"     # URL shown, waiting for the code
    success = "success"
    error = "error"
    cancelled = "cancelled"


@dataclass
class AgyLoginSession:
    id: str
    credential_id: str
    home: str
    label: str = ""
    url: str | None = None
    state: AgyLoginState = AgyLoginState.starting
    message: str | None = None
    # The Google account it signed in as, from agy's own "Logged in as".
    account: str | None = None
    # Who started it: only they may finish or cancel it (multi-tenancy.md §5).
    user_id: str | None = None
    # Renewing an existing credential: its home was there before this login
    # and stays after a failed one — removing it would revoke the sign-in
    # being renewed.
    reauth: bool = False
    _proc: Execution | None = field(default=None, repr=False)
    _task: asyncio.Task | None = field(default=None, repr=False)
    _scraped: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _exited: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _output: list[str] = field(default_factory=list, repr=False)
    _returncode: int | None = field(default=None, repr=False)
    _created_at: float = field(default=0.0, repr=False)


def build_agy_login_argv(gemini_dir: str) -> list[str] | None:
    """`[<agy>, "acp", "--login", "--gemini-dir", <dir>, …]`, or None when agy
    is not installed. A module function so tests can point it at a fake."""
    binary = _which_with_fallback("agy")
    if binary is None:
        return None
    return [binary, "acp", "--login", "--gemini-dir", gemini_dir, "--disable-telemetry"]


def antigravity_home_for(tenant: TenantId, credential_id: str) -> str:
    """The credential's home, in its owner's runtime: one per sign-in under
    the account's own `antigravity` directory."""
    if not credential_id or "/" in credential_id or credential_id in (".", ".."):
        raise ValueError(f"invalid credential id: {credential_id!r}")
    return posixpath.join(str(get_runtime().paths(tenant).antigravity_home), credential_id)


async def remove_antigravity_home(tenant: TenantId, credential_id: str) -> None:
    """Delete a credential's home — revoking the sign-in it holds. Logged,
    never raised: the caller is already unwinding."""
    try:
        await get_runtime().remove(
            tenant, antigravity_home_for(tenant, credential_id), recursive=True
        )
    except (OSError, ValueError, RuntimeOffline):
        logger.warning("could not remove the Antigravity home of %s", credential_id, exc_info=True)


def _kill(proc: Execution | None) -> None:
    if proc is not None and proc.returncode is None:
        proc.signal(signal.SIGKILL, group=True)


class AgyLoginManager:
    """Holds in-flight Antigravity sign-ins. Single instance, app-lifetime."""

    def __init__(self) -> None:
        self._sessions: dict[str, AgyLoginSession] = {}
        self._cleanups: set[asyncio.Task[None]] = set()

    async def start(
        self,
        label: str | None = None,
        *,
        reauth_credential_id: str | None = None,
        user_id: str | None,
    ) -> AgyLoginSession:
        """Spawn the login and return once agy has printed its URL."""
        credential_id = reauth_credential_id or uuid.uuid4().hex[:12]
        home = antigravity_home_for(user_id, credential_id)
        gemini = posixpath.join(home, GEMINI_SUBDIR)
        argv = build_agy_login_argv(gemini)
        if argv is None:
            raise RuntimeError(
                "The `agy` CLI isn't installed on the server, so Antigravity "
                "sign-in isn't available."
            )
        rt = get_runtime()
        await rt.make_dirs(user_id, gemini)
        try:
            proc = await rt.exec(
                ExecSpec(
                    tenant=user_id,
                    argv=argv,
                    env={**AGY_ENV, "PATH": augmented_path(None, os.path.dirname(argv[0]))},
                    base="agent",
                    cwd=home,
                    # The code is written here when the person pastes it.
                    stdin="pipe",
                    stderr="stdout",
                    process_group=True,
                )
            )
        except FileNotFoundError:
            if reauth_credential_id is None:
                await remove_antigravity_home(user_id, credential_id)
            raise RuntimeError("Could not launch the `agy` CLI for sign-in.")
        except RuntimeOffline:
            if reauth_credential_id is None:
                await remove_antigravity_home(user_id, credential_id)
            raise

        session = AgyLoginSession(
            id=uuid.uuid4().hex[:16],
            credential_id=credential_id,
            home=home,
            label=(label or "").strip(),
            user_id=user_id,
            reauth=reauth_credential_id is not None,
            _proc=proc,
            _created_at=asyncio.get_running_loop().time(),
        )
        session._task = asyncio.create_task(self._drive(session))
        self._sessions[session.id] = session
        self._gc()
        try:
            await asyncio.wait_for(session._scraped.wait(), _SCRAPE_TIMEOUT_SECONDS)
        except TimeoutError:
            pass
        if session.url is None:
            await self._fail(
                session,
                "Antigravity didn't print a sign-in link — check the server's "
                "network access to Google." + self._tail(session),
            )
            raise RuntimeError(session.message or "Antigravity sign-in failed to start")
        logger.info("Antigravity login %s: spawned (cred=%s)", session.id, credential_id)
        return session

    async def _drive(self, session: AgyLoginSession) -> None:
        """Read agy's output to the end: the URL, then "Logged in as …"."""
        proc = session._proc
        assert proc is not None and proc.stdout is not None
        buf = ""
        try:
            async for raw in proc.stdout:
                line = _ANSI_RE.sub("", raw.decode(errors="replace"))
                buf += line
                session._output.append(line.rstrip())
                del session._output[:-40]
                if session.url is None:
                    m = _AUTH_URL_RE.search(buf)
                    if m:
                        session.url = m.group(0)
                        session.state = AgyLoginState.pending
                        session._scraped.set()
                m = _LOGGED_IN_RE.search(buf)
                if m:
                    session.account = m.group(1)
        except Exception:
            logger.debug("Antigravity login %s: output read error", session.id, exc_info=True)
        session._returncode = await proc.wait()
        session._scraped.set()
        session._exited.set()

    async def submit_code(self, login_id: str, code: str) -> AgyLoginSession:
        """Hand agy the code and wait for it to finish signing in.

        Raises KeyError for an unknown login and RuntimeError for one that
        is not waiting for a code (the routes answer 404 / 400)."""
        session = self._sessions.get(login_id)
        if session is None:
            raise KeyError(login_id)
        if session.state is not AgyLoginState.pending:
            raise RuntimeError(f"this sign-in is {session.state.value}, not waiting for a code")
        proc = session._proc
        assert proc is not None
        code = code.strip()
        if not code or "\n" in code:
            raise RuntimeError("paste the code, or the address of the page Google showed")
        if proc.stdin is None or proc.stdin.is_closing():
            await self._fail(session, "the sign-in process is gone" + self._tail(session))
            return session
        try:
            proc.stdin.write((code + "\n").encode())
            await proc.stdin.drain()
        except (OSError, RuntimeError) as e:
            await self._fail(session, f"could not hand agy the code: {e}")
            return session
        try:
            await asyncio.wait_for(session._exited.wait(), _EXCHANGE_TIMEOUT_SECONDS)
        except TimeoutError:
            await self._fail(
                session,
                "Antigravity did not accept the code in time." + self._tail(session),
            )
            return session
        try:
            signed_in = await get_runtime().exists(
                session.user_id, posixpath.join(session.home, TOKEN_FILE)
            )
        except RuntimeOffline:
            signed_in = False
        if session._returncode == 0 and signed_in:
            session.state = AgyLoginState.success
            logger.info("Antigravity login %s: success", session.id)
        else:
            await self._fail(
                session,
                "Antigravity sign-in did not complete." + self._tail(session),
            )
        return session

    @staticmethod
    def _tail(session: AgyLoginSession) -> str:
        """agy's last words, for an error message — never the URL (it carries
        the PKCE challenge) and never a line we did not need."""
        lines = [
            ln for ln in session._output
            if ln.strip() and "accounts.google.com" not in ln
            and not ln.startswith("Open this link") and not ln.startswith("Then paste")
        ]
        return f" agy said: {lines[-1].strip()}" if lines else ""

    async def _reap(self, session: AgyLoginSession) -> None:
        if session._task is not None:
            await stopped_within(asyncio.shield(session._task), "agy login watcher", timeout=5.0)

    async def _fail(self, session: AgyLoginSession, message: str) -> None:
        session.state = AgyLoginState.error
        session.message = message
        _kill(session._proc)
        await self._reap(session)
        if not session.reauth:
            await remove_antigravity_home(session.user_id, session.credential_id)
        logger.info("Antigravity login %s: error — %s", session.id, message)

    async def cancel(self, login_id: str) -> None:
        session = self._sessions.get(login_id)
        if session is None or session.state in (AgyLoginState.success, AgyLoginState.error):
            return
        session.state = AgyLoginState.cancelled
        session.message = "cancelled by user"
        _kill(session._proc)
        await self._reap(session)
        if not session.reauth:
            await remove_antigravity_home(session.user_id, session.credential_id)
        logger.info("Antigravity login %s: cancelled", login_id)

    def get(self, login_id: str) -> AgyLoginSession | None:
        return self._sessions.get(login_id)

    async def shutdown(self) -> None:
        for session in list(self._sessions.values()):
            _kill(session._proc)
        self._sessions.clear()

    def _gc(self) -> None:
        now = asyncio.get_running_loop().time()
        for sid in [
            s.id for s in self._sessions.values() if now - s._created_at > _LOGIN_TTL_SECONDS
        ]:
            session = self._sessions.pop(sid)
            _kill(session._proc)
            if session.state in (AgyLoginState.starting, AgyLoginState.pending) and not session.reauth:
                # Abandoned half-way: the home it made holds no sign-in.
                task = asyncio.create_task(
                    remove_antigravity_home(session.user_id, session.credential_id)
                )
                self._cleanups.add(task)
                task.add_done_callback(self._cleanups.discard)


# Singleton — shut down in main.py's lifespan with the other login managers.
agy_login_manager = AgyLoginManager()
