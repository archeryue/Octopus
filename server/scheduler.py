from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from .aio import drain_cancelled
from .instance import instance
from .models import SessionStatus
from .schedule_ai import cron_trigger

if TYPE_CHECKING:
    from server.database import Database
    from server.session_manager import SessionManager

from .monitor import Event as _MonEvent
from .monitor import record as _mon_record
from .scoping import UNSCOPED

logger = logging.getLogger(__name__)

# The APScheduler job id of a fire owed by a drain is the schedule's id plus
# this, so it never replaces the schedule's own job.
_OWED_SUFFIX = ":owed"

# How often the clock is looked at (`_keep_time`).
LOOK_SECONDS = 20.0


class ScheduleRunner:
    def __init__(self, session_mgr: SessionManager, db: Database) -> None:
        # A fire that comes late runs, once, however late. APScheduler's own
        # default drops one that is more than a second late, and says so only in
        # the log: a reminder lost that way is lost for good.
        self._scheduler = AsyncIOScheduler(
            job_defaults={"misfire_grace_time": None, "coalesce": True}
        )
        self._clock: asyncio.Task[None] | None = None
        self._session_mgr = session_mgr
        self._db = db

    def next_run_at(self, schedule_id: str) -> str | None:
        """ISO timestamp of the next fire, straight from APScheduler's own
        trigger state — the only place that knows it for a cron in an
        arbitrary timezone. None when the schedule is disabled (no job) or the
        scheduler hasn't started yet."""
        try:
            job = self._scheduler.get_job(schedule_id)
        except Exception:
            return None
        run_time = getattr(job, "next_run_time", None) if job else None
        return run_time.isoformat() if run_time else None

    async def initialize(self) -> None:
        now = datetime.now(UTC)
        # An archived agent is out of use (multi-tenancy-gaps.md S7,
        # sidebar-pins.md §1): its schedules are kept, not registered.
        archived = {
            a["id"]
            for a in await self._db.load_agents(include_archived=True, user_id=UNSCOPED)  # unscoped: registers every account's schedules at startup
            if a.get("archived")
        }
        owed = set(await self._db.load_deferred_schedule_ids())
        for row in await self._db.load_schedules(user_id=UNSCOPED):  # unscoped: registers every account's schedules at startup
            if row["agent_id"] in archived:
                continue
            if row.get("run_at") and row["id"] in owed:
                # Came due during the drain before the restart that ended it:
                # owed a fire, not missed. `fire_deferred` below runs it.
                continue
            if row.get("run_at"):
                # One-time schedule: if the fire time is already past, it was
                # missed while the server was down. Delete it rather than
                # silently dropping or re-firing at startup.
                try:
                    run_date = datetime.fromisoformat(row["run_at"])
                    if run_date.tzinfo is None:
                        run_date = run_date.replace(tzinfo=UTC)
                    if run_date <= now:
                        logger.info(
                            "Removing missed one-time schedule %s (was due %s)",
                            row["id"],
                            row["run_at"],
                        )
                        await self._db.delete_schedule(row["id"])
                        continue
                except ValueError:
                    await self._db.delete_schedule(row["id"])
                    continue
            if row["enabled"]:
                self._add_job(row)
        # Metrics retention, on the durable scheduler this class already owns
        # rather than a second timer or a cron entry (§9 G2). Daily at 04:00
        # local: cheap, and outside any plausible working hour.
        self._scheduler.add_job(
            self._prune_metrics,
            CronTrigger(hour=4, minute=0),
            id="__metrics_retention__",
            replace_existing=True,
        )
        # Year-long sign-ins two weeks from their end: told once a day's sweep
        # finds them (durable-sign-ins.md §4).
        self._scheduler.add_job(
            self._tell_expiring_sign_ins,
            CronTrigger(hour=17, minute=0),
            id="__expiring_sign_ins__",
            replace_existing=True,
        )
        self._scheduler.start()
        self._clock = asyncio.create_task(self._keep_time(), name="schedule-clock")
        await self.fire_deferred()

    async def _keep_time(self) -> None:
        """Have the scheduler look at the clock again every little while.

        It sleeps until the next fire on the timer the event loop has, which is
        not the clock a schedule is written for. Where the two part — a WSL
        machine after a reboot, whose clock ran 4% ahead of its timers on
        2026-12-11, or one that slept — a sleep of hours ends minutes late."""
        while True:
            await asyncio.sleep(LOOK_SECONDS)
            self._scheduler.wakeup()

    async def fire_deferred(self) -> int:
        """Run, once each, the fires a release's drain held back
        (deploy-pipeline.md §7.3) — at startup, or when a drain ends without
        the restart it was for. Queued as jobs rather than awaited here, so a
        long turn does not hold up the caller. Returns how many were queued."""
        ids = await self._db.load_deferred_schedule_ids()
        for schedule_id in ids:
            self._scheduler.add_job(
                self._fire_owed,
                DateTrigger(run_date=datetime.now(UTC)),
                id=f"{schedule_id}{_OWED_SUFFIX}",
                args=[schedule_id],
                replace_existing=True,
            )
        if ids:
            logger.info("Running %d schedule fire(s) deferred by a drain", len(ids))
        return len(ids)

    async def _fire_owed(self, schedule_id: str) -> None:
        row = await self._schedule_row(schedule_id)
        # Cleared before firing: a fire that crashes is not owed twice.
        await self._db.update_schedule(schedule_id, deferred_fire_at=None)
        if row is None or not row["enabled"]:
            return
        await self._fire(
            row["id"], row["agent_id"], row["prompt"],
            row.get("origin_session_id"), row.get("run_at"),
        )

    def due_within(self, seconds: float) -> list[dict[str, str]]:
        """Schedules that will fire in the next `seconds`, soonest first — for
        the activity report a deploy shows (deploy-pipeline.md §7.3)."""
        now = datetime.now(UTC)
        out = []
        for job in self._scheduler.get_jobs():
            when = getattr(job, "next_run_time", None)
            if when is None or job.id.startswith("__") or job.id.endswith(_OWED_SUFFIX):
                continue
            if (when - now).total_seconds() <= seconds:
                out.append({"schedule_id": job.id, "next_run_at": when.isoformat()})
        return sorted(out, key=lambda d: d["next_run_at"])

    def _add_job(self, row: dict) -> None:
        # Recurrence priority: run_at (one-time) > cron > interval.
        args = [
            row["id"],
            row["agent_id"],
            row["prompt"],
            row.get("origin_session_id"),
            row.get("run_at"),
        ]
        common = dict(id=row["id"], args=args, replace_existing=True)
        if row.get("run_at"):
            run_date = datetime.fromisoformat(row["run_at"])
            self._scheduler.add_job(self._fire, DateTrigger(run_date=run_date), **common)
        elif row.get("cron"):
            # cron_trigger, not CronTrigger.from_crontab: crontab counts
            # day-of-week from Sunday and APScheduler from Monday
            # (schedule_ai._crontab_dow_field).
            trigger = cron_trigger(row["cron"], row.get("timezone") or "UTC")
            self._scheduler.add_job(self._fire, trigger, **common)
        else:
            self._scheduler.add_job(
                self._fire, "interval", seconds=row["interval_seconds"], **common
            )

    async def _fire(
        self,
        schedule_id: str,
        agent_id: str,
        prompt: str,
        origin_session_id: str | None = None,
        run_at: str | None = None,
    ) -> None:
        """Run the schedule's prompt for this fire.

        Two modes (agent-refactor.md §5.3/§5.6):

        * **Append into the origin session** — when the schedule was created from
          a `/schedule` chat command and that session is still live, the run is
          queued into it (`start_message`, so it lands behind any in-flight turn
          instead of being dropped) and the result shows up in the conversation
          the user already has open. The session is *not* archived.
        * **Fresh schedule-origin session** — no origin recorded, or it has since
          been deleted/archived. Materialize a throwaway session under the agent,
          run the prompt, and hide it on idle. Continuity across fires comes from
          agent memory, not a reused session.

        A fire never starts while the previous one is still outstanding
        (§"overlap"): a schedule that runs every 5 minutes and takes 10 would
        otherwise stack runs on top of each other until the box gives out. The
        skip is logged and the schedule keeps its cadence — the next tick tries
        again.

        One-time schedules (`run_at` is set) are deleted from the DB after firing
        regardless of success — APScheduler already removed the DateTrigger job.
        """
        now = datetime.now(UTC).isoformat()
        if instance.draining:
            # A release is waiting for the work in flight to finish; a fire
            # started now would either hold it up or be cut off. Owed instead,
            # and run once by whichever process comes next (`fire_deferred`).
            # Before the `try` below, so a one-time schedule is kept.
            await self._db.update_schedule(schedule_id, deferred_fire_at=now)
            _mon_record(_MonEvent(kind="schedule_fire", agent_id=agent_id,
                                 ok=False, error_code="deferred_by_drain",
                                 detail={"schedule_id": schedule_id}))
            logger.info("Schedule %s deferred: draining for a release", schedule_id)
            return
        row = await self._schedule_row(schedule_id)
        body = self._compose_prompt(row, prompt)

        # A disabled account's schedules stay — re-enabling brings them back —
        # but they do not fire (multi-tenancy-gaps.md S3; the schema comment on
        # `users.disabled_at` always promised this).
        from .deps import account_active

        agent = await self._db.get_agent(agent_id, UNSCOPED)  # unscoped: the runner reads the owner of whichever schedule fires
        if agent is None or agent.get("archived"):
            # Out of use (S7). Archiving removes the job, so this is a fire
            # that raced it — or an agent deleted with its job left behind,
            # which used to fail every tick until a restart. Either way the job
            # goes; unarchiving registers it again.
            await self.remove(schedule_id)
            logger.info("Schedule %s skipped and unregistered: its agent is archived or gone", schedule_id)
            return
        if not await account_active((agent or {}).get("user_id")):
            _mon_record(_MonEvent(kind="schedule_fire", agent_id=agent_id,
                                 ok=False, error_code="owner_disabled",
                                 detail={"schedule_id": schedule_id}))
            logger.info("Schedule %s skipped: its account is disabled", schedule_id)
            return

        try:
            if self._origin_session(schedule_id, agent_id, origin_session_id) is not None:
                if self._backlogged(origin_session_id):
                    logger.info(
                        "Schedule %s skipped: its session already has a fire "
                        "waiting to run",
                        schedule_id,
                    )
                    return
                try:
                    # Queue-aware: appends to the live session, waiting its turn if
                    # the user is mid-conversation rather than failing on a held lock.
                    await self._session_mgr.start_message(
                        origin_session_id, body, schedule_id=schedule_id
                    )
                    await self._db.update_schedule(
                        schedule_id,
                        last_run_at=now,
                        last_run_session_id=origin_session_id,
                    )
                except ValueError as e:
                    _mon_record(_MonEvent(kind="schedule_fire", agent_id=agent_id,
                                         ok=False, error_code="overlap_skip",
                                         detail={"schedule_id": schedule_id}))
                    logger.info("Schedule %s skipped: %s", schedule_id, e)
                except Exception:
                    logger.exception("Schedule %s failed", schedule_id)
                return

            if self._previous_fire_running(row):
                logger.info(
                    "Schedule %s skipped: the previous run (session %s) is "
                    "still going",
                    schedule_id,
                    (row or {}).get("last_run_session_id"),
                )
                return

            session = None
            try:
                session = await self._session_mgr.create_session(
                    agent_id, origin="schedule"
                )
                _mon_record(_MonEvent(
                    kind="schedule_fire", agent_id=agent_id, ok=True,
                    detail={"schedule_id": schedule_id},
                ))
                # Recorded BEFORE the turn runs: the overlap guard on the next
                # tick has to be able to see a fire that is still in flight,
                # and a fire that crashes mid-turn still leaves a session the
                # user can open and read.
                await self._db.update_schedule(
                    schedule_id, last_run_session_id=session.id
                )
                async for _event in self._session_mgr.send_message(
                    session.id, body, schedule_id=schedule_id
                ):
                    pass
                await self._db.update_schedule(schedule_id, last_run_at=now)
            except ValueError as e:
                _mon_record(_MonEvent(kind="schedule_fire", agent_id=agent_id,
                                     ok=False, error_code="overlap_skip",
                                     detail={"schedule_id": schedule_id}))
                logger.info("Schedule %s skipped: %s", schedule_id, e)
            except Exception:
                logger.exception("Schedule %s failed", schedule_id)
            finally:
                if session is not None:
                    await self._session_mgr.auto_archive_scheduled_session(session.id)
        finally:
            if run_at is not None:
                await self._db.delete_schedule(schedule_id)

    def _origin_session(
        self, schedule_id: str, agent_id: str, origin_session_id: str | None
    ):
        """The live session this fire appends into, or None for a fresh one.

        It must still exist *and* belong to the schedule's own agent. Creation
        checks the same thing, but a row is read back here and acted on, so
        the invariant is enforced at use as well (multi-tenancy-gaps.md §7.1):
        a fire never runs one account's prompt in another account's session.
        """
        if not origin_session_id:
            return None
        session = self._session_mgr.get_session(origin_session_id, user_id=UNSCOPED)  # unscoped: checked against the schedule's own agent just below
        if session is None:
            return None
        if session.agent_id != agent_id:
            logger.warning(
                "Schedule %s: origin session %s belongs to another agent; "
                "running this fire in a fresh session instead",
                schedule_id,
                origin_session_id,
            )
            return None
        return session

    async def _tell_expiring_sign_ins(self) -> None:
        """Best-effort, like the metrics sweep: a failure here must not
        disturb the schedules this runner exists to fire."""
        try:
            told = await self._session_mgr.tell_expiring_sign_ins()
            if told:
                logger.info("told %d person(s) a sign-in is ending", told)
        except Exception:
            logger.warning("expiring sign-in sweep failed", exc_info=True)

    async def _prune_metrics(self) -> None:
        """Drop metrics past the retention window. Best-effort: a pruning
        failure must not disturb the schedules this runner exists to fire."""
        from . import monitor as monitor_pkg

        store = monitor_pkg.monitor
        if store is None:
            return
        try:
            await store.prune()
        except Exception:
            logger.warning("metrics retention sweep failed", exc_info=True)

    async def _schedule_row(self, schedule_id: str) -> dict | None:
        """The schedule's current row, or None if it was deleted between the
        job firing and this lookup."""
        try:
            rows = await self._db.load_schedules(user_id=UNSCOPED)  # unscoped: the runner fires every account's schedules
        except Exception:
            logger.exception("Schedule %s: could not read its row", schedule_id)
            return None
        return next((r for r in rows if r["id"] == schedule_id), None)

    @staticmethod
    def _compose_prompt(row: dict | None, prompt: str) -> str:
        """The prompt with a marker saying where it came from.

        Every other machine-injected turn in Octopus announces itself —
        `[bg-task-result]`, `[agent-reply:…]` — and a schedule's didn't, so an
        agent woken at 07:00 could not tell its own daily run from something
        the user had just typed. That matters for what it does next: a
        scheduled run reports, it doesn't ask a follow-up question of someone
        who isn't there.
        """
        if not row:
            return prompt
        from .schedule_ai import recurrence_label_for

        name = (row.get("name") or "").strip() or "Scheduled task"
        # Whether this run may tell the person on their devices is the
        # schedule's switch, said in the turn itself (agent-notify.md §3): the
        # Agent decides whether to, and only when it may.
        if row.get("notify"):
            told = (
                "This schedule may notify the user: if what you find is "
                "something they would want to know now — the reminder itself, "
                "or the condition it watches for has happened — tell them with "
                "`octox notify`. Otherwise leave the result here for them to read."
            )
        else:
            told = (
                "Notifications are off for this schedule: leave the result "
                "here for the user to read, and do not run `octox notify`."
            )
        return (
            f"[scheduled:{name} — {recurrence_label_for(row)}]\n"
            f"This turn was started by a schedule, not by the user. Do the "
            f"work and report the result; nobody is waiting to answer "
            f"questions. {told}\n\n{prompt}"
        )

    def _backlogged(self, session_id: str) -> bool:
        """True when a session already has something queued.

        A fire queued behind the user's in-flight turn is fine and by design;
        a *second* fire queued behind the first one is a pile-up.
        """
        session = self._session_mgr.get_session(session_id, user_id=UNSCOPED)  # unscoped: a fire's backlog check, on the server's behalf
        return bool(session and session._pending_queue)

    def _previous_fire_running(self, row: dict | None) -> bool:
        """True while the session the last fire ran in is still working.

        Only meaningful for the throwaway-session mode: each fire gets its own
        session, so a busy one means the previous fire hasn't finished.
        """
        sid = (row or {}).get("last_run_session_id")
        if not sid:
            return False
        session = self._session_mgr.get_session(sid, user_id=UNSCOPED)  # unscoped: a fire's overlap check, on the server's behalf
        if session is None:
            return False
        return session.status != SessionStatus.idle or bool(session._pending_queue)

    async def add(self, row: dict) -> None:
        if row["enabled"]:
            self._add_job(row)

    async def remove(self, schedule_id: str) -> None:
        try:
            self._scheduler.remove_job(schedule_id)
        except JobLookupError:
            # No job registered — a disabled schedule never had one, and
            # removing twice is how delete-after-disable arrives here.
            pass

    async def remove_for_agent(self, agent_id: str) -> int:
        """Unregister an agent's jobs, keeping the rows — on archive or
        delete (S7). Returns how many were registered."""
        removed = 0
        for row in await self._db.load_schedules(user_id=UNSCOPED):  # unscoped: rows of one agent, already resolved through its owner by the caller
            if row["agent_id"] == agent_id and self._scheduler.get_job(row["id"]) is not None:
                await self.remove(row["id"])
                removed += 1
        return removed

    async def add_for_agent(self, agent_id: str) -> int:
        """Register an agent's enabled schedules again — on unarchive."""
        added = 0
        for row in await self._db.load_schedules(user_id=UNSCOPED):  # unscoped: rows of one agent, already resolved through its owner by the caller
            if row["agent_id"] == agent_id and row["enabled"]:
                await self.reschedule(row)
                added += 1
        return added

    async def reschedule(self, row: dict) -> None:
        await self.remove(row["id"])
        if row["enabled"]:
            self._add_job(row)

    async def shutdown(self) -> None:
        if self._clock is not None:
            self._clock.cancel()
            await drain_cancelled(self._clock, "schedule clock")
        self._scheduler.shutdown(wait=False)
