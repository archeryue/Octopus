"""One gate for every turn: a per-account cap and a global one
(multi-tenancy-gaps.md §7.5, H4/S4).

The cap used to be checked in one place — `start_message`, for a message that
started a turn — so a schedule's throwaway fire, a research leaf and a one-shot
were never counted, and there was no global cap at all (multi-tenancy.md §8
promises one). And it *raised*: every system injection (a bg result, a
delegation reply, a research report, a schedule's fire into its session) caught
the error as a generic failure and dropped the payload.

Now every turn takes a slot here before it runs, and waits for one instead of
failing — a cap delays work and never loses it. The one exception is an
injection whose purpose is to unblock a turn that already holds a slot (a
child agent waiting on its parent's answer): it is admitted over the cap, or
the parent's answer would wait for the child that waits for it.

A browser's own message is the other side of it: a person typing into a full
account is told so straight away (`would_admit`), rather than left watching a
spinner for a slot.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

from .. import monitor as _monitor
from ..config import settings
from ..monitor import Event as _MonEvent


class TurnGate:
    def __init__(self) -> None:
        self._per_user: Counter[str | None] = Counter()
        self._total = 0
        self._cond = asyncio.Condition()

    def held_by(self, user_id: str | None) -> int:
        """Slots one account is using."""
        return self._per_user[user_id]

    def held_total(self) -> int:
        """Slots in use across the box."""
        return self._total

    def would_admit(self, user_id: str | None) -> bool:
        """Whether a turn for `user_id` would start now, without waiting."""
        glob = settings.max_concurrent_turns
        if glob > 0 and self._total >= glob:
            return False
        # Before accounts there is no "account" to cap — only the box.
        per = settings.max_concurrent_turns_per_user
        if user_id is not None and per > 0 and self._per_user[user_id] >= per:
            return False
        return True

    @contextlib.asynccontextmanager
    async def slot(
        self, user_id: str | None, *, unblocks: bool = False, session_id: str | None = None
    ) -> AsyncIterator[None]:
        """Hold one slot for the body. Waits for one unless `unblocks`."""
        waited_from: float | None = None
        async with self._cond:
            if not unblocks and not self.would_admit(user_id):
                waited_from = time.monotonic()
                await self._cond.wait_for(lambda: self.would_admit(user_id))
            self._per_user[user_id] += 1
            self._total += 1
        if waited_from is not None:
            _monitor.record(_MonEvent(
                kind="turn_waited_for_slot", session_id=session_id,
                duration_ms=(time.monotonic() - waited_from) * 1000,
            ))
        try:
            yield
        finally:
            async with self._cond:
                self._per_user[user_id] -= 1
                if self._per_user[user_id] <= 0:
                    del self._per_user[user_id]
                self._total -= 1
                self._cond.notify_all()


class GatedRun:
    """A harness run that holds a turn slot from `start` until `stop` — how a
    research web leaf counts against the account's turns."""

    def __init__(self, run: Any, gate: TurnGate, owner: str | None) -> None:
        self._run = run
        self._gate = gate
        self._owner = owner
        self._slot: contextlib.AbstractAsyncContextManager[None] | None = None

    async def start(self, *args: Any, **kwargs: Any) -> Any:
        self._slot = self._gate.slot(self._owner)
        await self._slot.__aenter__()
        try:
            return await self._run.start(*args, **kwargs)
        except BaseException:
            await self._release()
            raise

    async def stop(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await self._run.stop(*args, **kwargs)
        finally:
            await self._release()

    async def _release(self) -> None:
        slot, self._slot = self._slot, None
        if slot is not None:
            await slot.__aexit__(None, None, None)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._run, name)


class GatedHarness:
    """A harness whose one-shots and runs take a turn slot for `owner`.

    Research leaves, schedule parsing and `/showme` resolution call the
    harness directly rather than through `send_message`, so they were never
    counted (H4). Wrapping the harness they are given counts them without
    those callers — or the harness layer, which knows nothing of accounts —
    changing.
    """

    def __init__(self, harness: Any, gate: TurnGate, owner: str | None) -> None:
        self._harness = harness
        self._gate = gate
        self._owner = owner

    async def run_oneshot(self, ctx: Any, **kwargs: Any) -> str:
        async with self._gate.slot(self._owner):
            result: str = await self._harness.run_oneshot(ctx, **kwargs)
            return result

    def create_run(self, config: Any) -> GatedRun:
        return GatedRun(self._harness.create_run(config), self._gate, self._owner)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._harness, name)

