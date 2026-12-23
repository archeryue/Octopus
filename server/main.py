import asyncio
import contextlib
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

# Clear this so the `claude` CLI subprocess doesn't think it's nested
# inside another Claude Code session (which would change its behavior).
os.environ.pop("CLAUDECODE", None)

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from . import api_v1, bundled_apps, deps, log_redaction, person_routes
from . import monitor as monitor_pkg
from .agent_manager import AgentManager
from .aio import drain_cancelled
from .app_agent import app_agent_manager
from .app_backends import backend_supervisor
from .app_tools import app_tool_manager
from .applications import application_manager
from .auth import verify_token
from .bg_tasks import bg_task_manager
from .channels import web as channel_web
from .channels.core import channel_manager
from .config import settings
from .connector_actions import ConnectorActions
from .connector_actions import set_actions as set_connector_actions
from .connector_manager import ConnectorManager
from .database import Database
from .delegations import delegation_manager
from .deps import ScopeUser
from .instance import TurnsRefused, instance
from .ledger import ledger_manager
from .mcp_http import lifespan as mcp_lifespan
from .mcp_http import mount_all as mount_mcp
from .models import CliUpdateRequest, CliUpdateStarted
from .monitor import Event as _MonEvent
from .monitor import MetricsStore, logbuffer
from .monitor import record as _mon_record
from .monitor import sampler as metrics_sampler
from .notifiers import notifier_manager
from .oauth_server import oauth_server
from .oauth_server import router as oauth_router
from .pages import PagesHost
from .plugin_views import PluginViews
from .plugin_views import set_views as set_plugin_views
from .routers import admin as admin_router
from .routers import (
    agents,
    artifacts,
    attachments,
    channels,
    connectors,
    credentials,
    files,
    notifiers,
    preferences,
    questions,
    schedules,
    sessions,
    ws,
)
from .routers import applications as applications_router
from .routers import auth as auth_router
from .routers import bg_tasks as bg_tasks_router
from .routers import delegations as delegations_router
from .routers import plugin_views as plugin_views_routes
from .routers import skills as skills_routes
from .runtime import RuntimeOffline
from .scheduler import ScheduleRunner
from .session_manager import session_manager
from .tunnel import CloudflareTunnel
from .users import UserManager
from .workspace import WorkspaceError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Before uvicorn logs its first request. uvicorn's own logging setup replaces
# the access logger's handlers but keeps its filters.
log_redaction.install()
# What `/api/v1/monitor/logs` serves (octo-cli.md §7.5).
logbuffer.install()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Passive (deploy-pipeline.md §7.2): a copy of the data — the pre-release
    # check or the bak.endlex.ai mirror. Everything below that would act on the
    # world is skipped; `tests/test_passive.py` pins each one.
    passive = settings.passive
    if passive:
        logger.warning("passive: serving a copy of the data; nothing will run")
    # The runtime first: a remote provider connects and learns its layout here,
    # and everything below reaches a tenant's files or history through it
    # (runtime-providers.md §12, §14). LocalRuntime has nothing to do.
    from .runtime import get_runtime

    await get_runtime().start()
    db = Database(settings.db_path)
    await db.initialize()
    if passive:
        # Read before anything below writes: the startup sweeps add rows of
        # their own (an interrupted turn's marker), and "data as of" means the
        # newest row the copy came with.
        instance.data_as_of = await db.newest_message_at()
    await session_manager.initialize(db)
    app.state.db = db

    # Initialize scheduler. Built either way, because the schedules routes ask
    # it for next-run times; only started when not passive.
    schedule_runner = ScheduleRunner(session_manager, db)
    if not passive:
        await schedule_runner.initialize()
    app.state.schedule_runner = schedule_runner
    session_manager.set_schedule_runner(schedule_runner)
    schedules._db = db
    schedules._runner = schedule_runner
    agents.set_manager(AgentManager(db))
    connector_manager = ConnectorManager(db)
    remote_connectors = connectors.set_manager(connector_manager)
    # A Plugin's page in a conversation (mcp-apps-host.md §6, §7).
    set_plugin_views(PluginViews(remote_connectors, session_manager))
    # Host-executed connector actions (endlexapi-connector.md §2): the one
    # place their confirmation policy is enforced, for agents and apps alike.
    set_connector_actions(ConnectorActions(connector_manager, session_manager))
    applications_router.set_manager(application_manager)
    auth_router.set_db(db)
    # Accounts. Bound like the other managers; `deps.current_user` resolves
    # every request's bearer through it (multi-tenancy.md §5.1).
    deps.set_user_manager(UserManager(db))
    credentials.set_db(db)
    notifiers.set_db(db)
    preferences.set_db(db)
    notifier_manager.set_db(db)
    session_manager.set_notifier_manager(notifier_manager)
    if not passive:
        await notifier_manager.load()

    # Bg task worker — lives in this FastAPI process so spawned
    # subprocesses survive any per-turn `claude --print` lifetime. The
    # deliver callback synthesizes a user message into the session; the
    # broadcast callback pushes status events to all WS clients.
    bg_task_manager.bind(
        db=db,
        deliver_cb=session_manager.deliver_bg_result,
        broadcast_cb=session_manager._broadcast,
    )
    if not passive:
        await bg_task_manager.start()

    # Agent-to-agent delegations (agent-collaboration.md). Subscribes to
    # the session-manager broadcast bus and routes child-session
    # replies/errors back into the parent session as injected turns.
    delegation_manager.bind(session_mgr=session_manager, db=db)

    # The Ledger (ledger-and-agentboard.md §3): a bus subscriber that only
    # queues, and one writer task that records every session's work and
    # backfills the sessions that predate it. After the bg worker has settled
    # what is still running, which the Ledger's restart reset reads. A passive
    # copy runs no turns and writes nothing, so it has no Ledger writer.
    if not passive:
        ledger_manager.bind(session_manager, db)
        await ledger_manager.start()

    # Applications (applications.md). Subscribes to the session broadcast bus
    # so a build session's turns drive each application's building/ready/failed
    # status.
    application_manager.bind(session_mgr=session_manager, db=db)
    app_tool_manager.bind(db=db, session_mgr=session_manager)
    # The applications that ship with Octopus (apps-in-the-conversation.md
    # §7): every account gets a row for each, and the rows follow what this
    # install ships — before any icon is looked for or any app is served.
    await bundled_apps.sync(db)
    # Pick up icons for applications that already exist. Discovery otherwise
    # only runs after a build, so an app that already ships a logo would keep
    # showing the generic fallback until someone rebuilt it.
    await application_manager.refresh_icons()
    # Applications with a backend (application-backends.md): stop the ones
    # nobody is using, and never leave one running past our own exit.
    if not passive:
        backend_supervisor.start_reaper()
    # Applications talking to agents (app-agent-access.md). Also a bus
    # subscriber: it turns a conversation session's events into the small
    # vocabulary an app consumes.
    app_agent_manager.bind(
        session_mgr=session_manager, db=db, app_mgr=application_manager
    )

    # Channels (channels.md): what connects to this install's Agents from
    # outside. Bound here; its connections open once everything else is up.
    channel_manager.bind(session_manager, db)
    oauth_server.bind(db)

    # An install that gained accounts before uploads, prompt spills and Codex
    # homes were per-account still has its accounts' in the shared
    # directories; move them to their owners' before anything looks (§12).
    if not passive and await db.count_users() > 0:
        from .bootstrap import move_files_to_owners

        try:
            await move_files_to_owners(db)
        except Exception:
            logger.exception("moving files to their owners failed; retried next start")

    # Image attachments uploaded before their dimensions were recorded get
    # them now, so their thumbnails reserve the right box (chat-scroll.md §5.1).
    from .attachments import backfill_dimensions

    # Once per install: every upload since records its dimensions itself, and
    # walking every transcript in every runtime on each boot would cost more
    # than it ever finds (runtime-providers.md §14).
    if not passive and await db.history_state("image_dimensions_backfilled_at") is None:
        try:
            filled = await backfill_dimensions(db)
            if filled:
                logger.info("recorded image dimensions on %d older messages", filled)
            await db.set_history_state(
                "image_dimensions_backfilled_at", datetime.now(UTC).isoformat()
            )
        except Exception:
            logger.exception("image dimensions backfill failed; thumbnails fall back to a fixed box")

    # Every file the user ever sent is an artifact (apps-in-the-conversation.md
    # §6.2). Uploads since record theirs in the request that saves them; the
    # ones an install already had are made once, from each transcript's
    # attachment metadata — like the dimensions above, once, because it walks
    # every transcript in every runtime.
    from .artifacts import backfill_uploads

    if not passive and await db.history_state("upload_artifacts_backfilled_at") is None:
        try:
            made = await backfill_uploads(db)
            if made:
                logger.info("made artifacts of %d earlier uploads", made)
            await db.set_history_state(
                "upload_artifacts_backfilled_at", datetime.now(UTC).isoformat()
            )
        except Exception:
            logger.exception("upload artifacts backfill failed; retried next start")

    # Each upload dated by its file rather than by the backfill above, and a
    # version 1 for every artifact made before versions were kept
    # (artifacts-gallery-and-versions.md §6, §3.2) — once each.
    from .artifacts import backfill_versions, repair_upload_dates

    for stamp, step, said in (
        ("upload_artifact_dates_repaired_at", repair_upload_dates, "dated %d uploads by their files"),
        ("artifact_versions_backfilled_at", backfill_versions, "kept a first version of %d artifacts"),
    ):
        if passive or await db.history_state(stamp) is not None:
            continue
        try:
            done = await step(db)
            if done:
                logger.info(said, done)
            await db.set_history_state(stamp, datetime.now(UTC).isoformat())
        except Exception:
            logger.exception("%s failed; retried next start", stamp)

    # What the engines kept of the turns before usage was recorded
    # (usage.md §6): once per install, in the background — it reads every
    # transcript in every runtime, and nothing waits on it.
    from .usage.backfill import backfill_once

    usage_backfill_task = (
        asyncio.create_task(backfill_once(db), name="usage-backfill") if not passive else None
    )

    # Start Cloudflare Tunnel if enabled
    tunnel: CloudflareTunnel | None = None
    if settings.enable_tunnel and not passive:
        tunnel = CloudflareTunnel(port=settings.port)
        url = await tunnel.start()
        if url:
            print("\n" + "=" * 60)
            print(f"  Tunnel URL: {url}")
            print("=" * 60 + "\n")
            logger.info("Cloudflare Tunnel active: %s", url)

    # Idle-process reaper (inline-steering.md §7): a session keeps its CLI
    # process after a turn so the next one skips the ~1.5s spawn, and this
    # drops the ones that stop earning their ~255MB.
    if not passive:
        session_manager.start_reaper()

    # The MCP tool namespaces are served from this app rather than spawned per
    # session (polish-2026-09.md §4 B1). Each one's session manager has to be
    # running before it will answer, and mounting does not start it, so they run
    # for the lifetime of the app.
    metrics = MetricsStore(settings.metrics_db_path, settings.metrics_retention_days)
    await metrics.initialize()
    metrics.start()
    monitor_pkg.set_store(metrics)
    await metrics.prune()  # honour retention on every boot, not only on a timer
    sampler_task = None
    if not passive:
        sampler_task = asyncio.create_task(
            metrics_sampler.run(
                settings.db_path,
                held_process_count=lambda: len(getattr(session_manager, "_held", {}) or {}),
            )
        )

    # Whether each harness CLI is installed, runs and is current
    # (harness-errors.md §5). Read-only — `<cli> --version` and one registry
    # request — so a passive copy runs it too: a pre-release check is exactly
    # where a broken CLI in the new image should show.
    from .harness.health import cli_health

    if settings.harness_health_interval_seconds > 0:
        cli_health.start(settings.harness_health_interval_seconds)

    async with mcp_lifespan(app), channel_web.endpoints.serving():
        logger.info("MCP namespaces served in-process: %s", ", ".join(_mcp_mounts))
        # /health answers 200 from here until shutdown begins: the database is
        # open and migrated, and every manager is bound.
        app.state.ready = True
        # SIGTERM is seen before uvicorn starts waiting on open requests, so a
        # long-poll answers at once instead of holding the exit until `docker
        # stop` SIGKILLs it (instance.py).
        instance.start_serving()
        unwatch_signals = instance.watch_exit_signals()
        try:
            await channel_manager.start()
            yield
        finally:
            app.state.ready = False
            # However the server was stopped — a signal, or a runner with none
            # (a test client) — anything still parked lets go now.
            instance.mark_stopping()
            unwatch_signals()
            # First of the managers: no message is taken that nobody will
            # answer. What is already written goes out after the next start.
            await channel_manager.shutdown()

    await cli_health.stop()
    if sampler_task is not None:
        sampler_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sampler_task
    monitor_pkg.set_store(None)
    await metrics.stop()

    await session_manager.stop_reaper()
    await session_manager.stop_all_held_processes()
    await backend_supervisor.shutdown()
    await remote_connectors.close()

    if tunnel:
        await tunnel.stop()

    # Clean up any in-flight OAuth login subprocesses before we tear down DB.
    from .oauth_login import oauth_login_manager
    await oauth_login_manager.shutdown()
    from .codex_login import codex_login_manager
    await codex_login_manager.shutdown()
    from .antigravity_login import agy_login_manager
    await agy_login_manager.shutdown()

    await drain_cancelled(usage_backfill_task, "usage backfill")
    await bg_task_manager.shutdown()
    app_agent_manager.shutdown()
    application_manager.shutdown()
    delegation_manager.shutdown()
    if not passive:
        await ledger_manager.stop()
        await schedule_runner.shutdown()
    # Last of the execution owners: every process above has been stopped by
    # its own owner, so all that is left is the runtime's pending releases —
    # and, once the database below has drained the turns still writing, its
    # history (closed after `db.close()`).
    # `db.close()` drains the turns still in flight first — they are registered
    # as a close hook when the manager is initialized — so nothing is left
    # awaiting a connection that has gone.
    await db.close()
    await get_runtime().shutdown()


app = FastAPI(title="Octopus", version="0.1.0", lifespan=lifespan)
app.state.ready = False


@app.exception_handler(TurnsRefused)
async def _turns_refused(_request: Request, exc: TurnsRefused) -> JSONResponse:
    """Passive, or draining for a release: the request is fine, the instance
    is not taking work. 503, so a client knows to try again rather than fix
    anything."""
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

@app.exception_handler(RuntimeOffline)
async def _runtime_offline(_request: Request, exc: RuntimeOffline) -> JSONResponse:
    """An account's runtime that cannot be reached (runtime-providers.md §13).
    503 with the provider's reason — the request was fine, the place it needed
    to run is not there — and `code` so a client can say which."""
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": f"Your workspace can't be reached right now: {exc.reason}",
            "code": "runtime_offline",
        },
    )


@app.exception_handler(WorkspaceError)
async def _workspace_error(_request: Request, exc: WorkspaceError) -> JSONResponse:
    """A path outside what this account may reach is a bad request, not a crash.

    `confine()` is raised from inside the session manager, several frames below
    any route, and nothing caught it: naming a working directory outside your
    workspace answered 500 with a traceback in the log (multi-tenancy.md §6).
    One handler rather than a `try` per route, because every path that resolves
    a working directory goes through the same check.
    """
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST, content={"detail": exc.message}
    )


# Mounted before the routers so the /mcp/* prefix is claimed explicitly, and at
# import time because `lifespan` needs the same server instances (module import
# is cached, so both see one object per namespace).
_mcp_mounts = mount_mcp(app)


# What a passive instance still accepts besides reads: signing in and out, so
# that the copy can be looked at. Everything else that writes is refused —
# the copy's database would take it, but a write is how a request reaches the
# world (an OAuth flow, a CLI sign-in, a schedule, a tool call over /mcp).
_PASSIVE_WRITES_ALLOWED = frozenset({"/api/auth/login", "/api/auth/logout"})
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@app.middleware("http")
async def _passive_is_read_only(request, call_next):
    if (
        settings.passive
        and request.method not in _READ_METHODS
        and request.url.path not in _PASSIVE_WRITES_ALLOWED
    ):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "This is a read-only copy of Octopus."},
        )
    return await call_next(request)


# Who carrying an agent's bearer may use the person's own routes (octo-cli.md
# §8.11): as middleware, so no route can be the one that forgot to check.
app.middleware("http")(person_routes.middleware)


@app.middleware("http")
async def _record_request(request, call_next):
    """Time every request, labelled by route template.

    The template matters: labelling by raw path would mint a new dimension per
    session id and make the table useless within a day (§9 G1).

    A long-poll (a handler that sets `request.state.long_poll`) is tagged so
    latency questions can leave it out: it lasts as long as the user takes to
    answer, and its 408 is the designed "nothing yet", not an error.
    """
    started = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    template = getattr(route, "path", None) or request.url.path
    long_poll = getattr(request.state, "long_poll", False)
    detail = {"route": template, "method": request.method}
    if long_poll:
        detail["long_poll"] = True
    failed = response.status_code >= 400 and not (long_poll and response.status_code == 408)
    _mon_record(_MonEvent(
        kind="http",
        duration_ms=(time.perf_counter() - started) * 1000,
        ok=response.status_code < 500,
        error_code=str(response.status_code) if failed else None,
        detail=detail,
    ))
    return response


@app.middleware("http")
async def _no_store_on_missing(request, call_next):
    """Never let a 404 be cached.

    We send no `Cache-Control` on a 404, so a CDN in front of us is free to
    invent one — Cloudflare caches error responses for static-looking paths for
    four hours. The consequence is nasty and non-obvious: the FIRST request for
    an asset that doesn't exist yet poisons that URL long after the file lands,
    so a newly added icon or script is invisible to everyone behind the edge
    while the origin serves it perfectly. Cost real debugging time once; this
    makes it structurally impossible.
    """
    response = await call_next(request)
    if response.status_code == 404:
        response.headers["Cache-Control"] = "no-store"
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Last added is outermost: nothing of Octopus's sees a request for the pages origin.
app.add_middleware(PagesHost)

app.include_router(agents.router)
app.include_router(applications_router.router)
# /apps/{id}/… — the application itself. Registered before the SPA catch-all
# mount so it wins the path (applications.md §3).
app.include_router(applications_router.static_router)
# /api/sessions/{sid}/cards — the drawn app cards a conversation reloads.
app.include_router(applications_router.session_router)
app.include_router(sessions.router)
app.include_router(attachments.router)
app.include_router(artifacts.router)
app.include_router(files.router)
app.include_router(bg_tasks_router.router)
app.include_router(delegations_router.router)
app.include_router(questions.router)
app.include_router(schedules.router)
app.include_router(credentials.router)
app.include_router(auth_router.router)
app.include_router(connectors.router)
app.include_router(connectors.public_router)
app.include_router(plugin_views_routes.router)
app.include_router(skills_routes.router)
app.include_router(connectors.agent_router)
app.include_router(channels.router)
app.include_router(notifiers.router)
app.include_router(preferences.router)
app.include_router(ws.router)
app.include_router(admin_router.router)
app.include_router(api_v1.router)
# Signing an outside app in, and where it then calls (channels.md §5, §7).
app.include_router(oauth_router)
app.include_router(channel_web.router)
channel_web.mount(app)


@app.get("/api/backends")
async def list_backends(user: deps.SignedInUser, _: str = Depends(verify_token)):
    """Which AI backends are usable on this host (codex-backend.md §6.1).
    A harness kind appears only when its CLI resolves on PATH. `claude-code`
    is always listed (the default) even if not yet installed, matching the
    historical contract. `health` is the last CLI check per registered kind
    (harness-errors.md §5) — empty until the first one finishes — and says
    that a newer release exists only to whoever can release it (§5.1): the
    admin, or the operator of an install with no accounts yet."""
    from .harness import available_backends, get_harness

    available = available_backends()
    if "claude-code" not in available:
        available = ["claude-code", *available]
    # Per-backend model shortlists, for `/model`'s picker. A shortlist, not a
    # whitelist — see `RuntimeProfile.models`.
    models: dict[str, list[str]] = {}
    for kind in available:
        try:
            models[kind] = list(get_harness(kind).profile.models)
        except Exception:
            models[kind] = []
    from .harness import all_backends
    from .harness.health import cli_health

    # Everything the UI says about a backend comes from here, so a backend
    # added to the harness needs no frontend change to be named, picked or
    # signed in to: `registered` in display order, what each is called, and
    # how it signs in — the method (`oauth_redirect` | `device_code`), whose
    # account, and whether the result is a secret Octopus keeps encrypted or
    # a directory the CLI keeps its own token in. null: no in-app sign-in.
    registered = all_backends()
    display = {k: get_harness(k).profile.display_name for k in registered}
    login: dict[str, dict[str, str] | None] = {}
    for k in registered:
        profile, driver = get_harness(k).profile, get_harness(k).login
        login[k] = (
            {
                "method": driver.method.value,
                "with": profile.sign_in_with,
                "keeps": "directory" if profile.credential_style == "home_dir" else "secret",
            }
            if driver is not None
            else None
        )
    return {
        "available": available,
        "registered": registered,
        "display": display,
        "login": login,
        "models": models,
        "health": cli_health.snapshot(updates=_may_update_clis(user)),
    }


def _may_update_clis(user: dict | None) -> bool:
    """`SignedInUser` is None only before accounts exist, when the one person
    holding the install token is its operator."""
    return user is None or bool(user.get("is_admin"))


@app.post("/api/backends/health")
async def recheck_backends(
    _: str = Depends(verify_token), *, _operator: deps.OperatorUser
):
    """Ask every harness CLI for its version again, now (harness-errors.md §5)
    — the Harness page's "Check again", for after an install or upgrade.
    Concurrent callers share one check. The operator's: it spawns processes
    on the host and reports on the install, not on anybody's account."""
    from .harness.health import cli_health

    await cli_health.refresh()
    return {"health": cli_health.snapshot()}


@app.post(
    "/api/backends/{backend}/update",
    response_model=CliUpdateStarted,
    responses={201: {"model": CliUpdateStarted}},
)
async def update_backend_cli(
    backend: str,
    req: CliUpdateRequest,
    response: Response,
    session_manager: deps.SessionMgr,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
    *,
    _operator: deps.OperatorUser,
):
    """Release a newer version of a harness CLI (harness-errors.md §5.1): hand
    it to one of the caller's agents as a session that moves the image's pins
    and releases them, staging before production. Nothing is installed here.
    The admin's alone; 201 with the new session, or 200 with the one already
    releasing this version."""
    from .cli_updates import UpdateRefused, start_update
    from .harness import has_backend
    from .harness.health import cli_health

    if not has_backend(backend):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown backend: {backend}")
    agent = await session_manager.db.get_agent(req.agent_id, user_id)
    if agent is None or agent.get("archived"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    try:
        started = await start_update(
            session_manager, backend=backend, health=cli_health.current(backend), agent=agent
        )
    except UpdateRefused as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e))
    response.status_code = status.HTTP_201_CREATED if started.created else status.HTTP_200_OK
    from .routers.sessions import _to_session_info

    return CliUpdateStarted(
        session=_to_session_info(session_manager.sessions[started.session_id]),
        created=started.created,
    )


@app.get("/health")
async def health(request: Request) -> JSONResponse:
    """Whether this instance can serve, and which build it is
    (deploy-pipeline.md §7.1).

    200 only when the database answers and the startup has finished — a
    release is verified against this, so "the process is up" is not enough.
    `sha` is what tells EndlexAPI the new build is the one answering. No
    authentication: it carries nothing about anybody's data.
    """
    body: dict[str, object] = {
        "status": "ok",
        "sha": instance.release.sha,
        "release": instance.release.release,
        "started_at": instance.started_at,
        "passive": instance.passive,
        "draining": instance.draining,
    }
    if instance.passive:
        body["data_as_of"] = instance.data_as_of
    db = getattr(request.app.state, "db", None)
    if not getattr(request.app.state, "ready", False) or db is None:
        body["status"] = "starting"
        return JSONResponse(status_code=503, content=body)
    try:
        body["schema"] = await db.schema_fingerprint()
    except Exception as e:
        logger.exception("/health: the database did not answer")
        body["status"] = "error"
        body["error"] = f"database: {type(e).__name__}"
        return JSONResponse(status_code=503, content=body)
    return JSONResponse(content=body)


class SpaFiles(StaticFiles):
    """The built frontend. The page that lets an outside app in (`/?allow=`,
    channels.md §5) is never shown inside another page, where its Allow button
    could be dressed up as something else; the service worker is never
    cached."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if path == "sw.js":
            # The service worker (browser-notifications.md): asked for again
            # on every load, so a release's new one is the one that runs.
            response.headers["Cache-Control"] = "no-cache"
        if "allow" in parse_qs(scope.get("query_string", b"").decode("latin-1"), True):
            response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response


# Serve built frontend as static files (SPA catch-all).
# Mounted after API routes so /api/*, /ws, /health take priority.
_dist_dir = Path(__file__).resolve().parent.parent / "web" / "dist"
if _dist_dir.is_dir():
    app.mount("/", SpaFiles(directory=str(_dist_dir), html=True), name="spa")


def run():
    uvicorn.run(
        "server.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        # uvicorn waits for open requests before running `lifespan`'s teardown,
        # and without this it waits for ever. Requests that wait on purpose
        # answer as soon as the process is stopping (instance.py), so this is
        # the backstop for one that does not: it leaves the teardown its time
        # inside `docker stop`'s 30 s (deploy-pipeline.md §7).
        timeout_graceful_shutdown=settings.shutdown_grace_seconds,
    )


if __name__ == "__main__":
    run()
