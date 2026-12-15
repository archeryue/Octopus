"""Recurring prompts, owned by an agent.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

from typing import Any

from ..scoping import UNSCOPED
from .base import DatabaseBase


class SchedulesMixin(DatabaseBase):

    async def save_schedule(
        self,
        schedule_id: str,
        agent_id: str,
        name: str,
        prompt: str,
        created_at: str,
        interval_seconds: int | None = None,
        cron: str | None = None,
        timezone: str | None = None,
        recurrence_label: str | None = None,
        enabled: bool = True,
        origin_session_id: str | None = None,
        run_at: str | None = None,
        notify: bool = False,
    ) -> None:
        """Persist a schedule. Recurrence is one of `interval_seconds`, `cron`
        (with `timezone`), or `run_at` (ISO datetime, fires once then auto-deletes).
        `origin_session_id`, when set, is the session the `/schedule` command was
        typed in — fires append into it instead of a throwaway session."""
        await self._ensure_connected()
        await self.conn.execute(
            "INSERT INTO schedules (id, agent_id, origin_session_id, name, prompt, "
            "interval_seconds, cron, timezone, recurrence_label, enabled, "
            "created_at, run_at, notify) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                schedule_id,
                agent_id,
                origin_session_id,
                name,
                prompt,
                interval_seconds,
                cron,
                timezone,
                recurrence_label,
                int(enabled),
                created_at,
                run_at,
                int(notify),
            ),
        )
        await self.conn.commit()

    async def load_schedules(
        self, user_id: str | None
    ) -> list[dict[str, Any]]:
        """Every schedule, or only the ones an account owns.

        `schedules` carries no `user_id` of its own: a schedule belongs to an
        agent, and the agent has the owner (multi-tenancy.md §5). Joining is
        therefore the definition, not an optimisation — a copy of the column
        here would be a second answer to the same question, free to disagree
        with the first.

        `user_id=None` is "no scoping asked for", which is what the scheduler
        wants: it fires everybody's jobs from one process.
        """
        await self._ensure_connected()
        sql = (
            "SELECT s.id, s.agent_id, s.name, s.prompt, s.interval_seconds, s.cron, "
            "s.timezone, s.recurrence_label, s.enabled, s.created_at, s.last_run_at, "
            "s.origin_session_id, s.run_at, s.last_run_session_id, s.notify, "
            # The last time a fire told the person (agent-notify.md §4): read
            # from the record, never stored on the schedule.
            "n.created_at, n.title, n.session_id FROM schedules s "
            "LEFT JOIN agent_notifications n ON n.id = ("
            "SELECT m.id FROM agent_notifications m WHERE m.schedule_id = s.id "
            "ORDER BY m.created_at DESC LIMIT 1)"
        )
        params: list[Any] = []
        if user_id is not None:
            sql += " JOIN agents a ON a.id = s.agent_id WHERE a.user_id = ?"
            params.append(user_id)
        cursor = await self.conn.execute(sql, params)
        rows = await cursor.fetchall()
        return [
            {
                "id": row[0],
                "agent_id": row[1],
                "name": row[2],
                "prompt": row[3],
                "interval_seconds": row[4],
                "cron": row[5],
                "timezone": row[6],
                "recurrence_label": row[7],
                "enabled": bool(row[8]),
                "created_at": row[9],
                "last_run_at": row[10],
                "origin_session_id": row[11],
                "run_at": row[12],
                "last_run_session_id": row[13],
                "notify": bool(row[14]),
                "last_notified_at": row[15],
                "last_notified_title": row[16],
                "last_notified_session_id": row[17],
            }
            for row in rows
        ]

    async def delete_schedule(self, schedule_id: str) -> None:
        await self._ensure_connected()
        await self.conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        await self.conn.commit()

    async def repoint_schedules_origin(
        self, old_session_id: str, new_session_id: str
    ) -> list[dict[str, Any]]:
        """Move every schedule anchored to `old_session_id` onto
        `new_session_id` (used when a session is archived and replaced — its
        schedules should keep appending into the live successor thread). Returns
        the affected schedule rows (post-update) so the caller can re-register
        their jobs. No-op returning [] when nothing points at the old session."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id FROM schedules WHERE origin_session_id = ?",
            (old_session_id,),
        )
        affected = {row[0] for row in await cursor.fetchall()}
        if not affected:
            return []
        await self.conn.execute(
            "UPDATE schedules SET origin_session_id = ? WHERE origin_session_id = ?",
            (new_session_id, old_session_id),
        )
        await self.conn.commit()
        return [r for r in await self.load_schedules(user_id=UNSCOPED) if r["id"] in affected]  # unscoped: the rows this method just repointed, selected by id above

    async def load_deferred_schedule_ids(self) -> list[str]:
        """Schedules owed a fire that a release's drain held back
        (deploy-pipeline.md §7.3), oldest first. Every account's: the runner
        fires them all."""
        await self._ensure_connected()
        cursor = await self.conn.execute(
            "SELECT id FROM schedules WHERE deferred_fire_at IS NOT NULL "
            "ORDER BY deferred_fire_at"
        )
        return [row[0] for row in await cursor.fetchall()]

    async def update_schedule(self, schedule_id: str, **fields: Any) -> None:
        await self._ensure_connected()
        allowed = {
            "name",
            "prompt",
            "interval_seconds",
            "cron",
            "run_at",
            "timezone",
            "recurrence_label",
            "enabled",
            "last_run_at",
            "last_run_session_id",
            "deferred_fire_at",
            "notify",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        for flag in ("enabled", "notify"):
            if flag in updates:
                updates[flag] = int(updates[flag])
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [schedule_id]
        await self.conn.execute(
            f"UPDATE schedules SET {set_clause} WHERE id = ?",
            values,
        )
        await self.conn.commit()
