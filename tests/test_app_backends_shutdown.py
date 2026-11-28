"""BackendSupervisor.shutdown with the reaper running — what every server
stop does.

The reaper re-raises its own cancellation (it must, to stop), and
`CancelledError` is a BaseException: a `suppress(Exception)` around awaiting
it let it out of `shutdown()`, which aborted `lifespan`'s teardown at that
line — app backends, the tunnel, bg tasks, the scheduler and `db.close()`
never ran, and uvicorn logged "Application shutdown failed" on every restart.
"""
from __future__ import annotations

import asyncio

import pytest

from server.app_backends import BackendSupervisor


async def test_shutdown_with_the_reaper_running_finishes_and_stops_every_backend(monkeypatch):
    sup = BackendSupervisor()
    stopped: list[bool] = []

    async def fake_stop_all() -> int:
        stopped.append(True)
        return 0

    monkeypatch.setattr(sup, "stop_all", fake_stop_all)
    sup.start_reaper()
    reaper = sup._reaper
    assert reaper is not None
    await asyncio.sleep(0)  # the reaper is parked in its sleep, as in production

    await asyncio.wait_for(sup.shutdown(), timeout=2)  # returns, not CancelledError

    assert reaper.cancelled()
    assert stopped == [True]
    assert sup._reaper is None


async def test_shutdown_that_is_itself_cancelled_still_says_so(monkeypatch):
    """Swallowing the reaper's cancellation must not swallow the caller's."""
    sup = BackendSupervisor()
    entered = asyncio.Event()

    async def slow_stop_all() -> int:
        entered.set()
        await asyncio.sleep(3600)
        return 0

    monkeypatch.setattr(sup, "stop_all", slow_stop_all)
    sup.start_reaper()
    await asyncio.sleep(0)

    outer = asyncio.create_task(sup.shutdown())
    # Reaching stop_all is the first claim: a shutdown that raised on the
    # reaper's cancellation never gets there.
    await asyncio.wait_for(entered.wait(), timeout=2)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(outer, timeout=2)


async def test_shutdown_cancelled_while_awaiting_the_reaper_still_says_so(monkeypatch):
    """The window between cancelling the reaper and its finishing: a cancel
    of shutdown() landing there is the caller's, and must propagate."""
    sup = BackendSupervisor()
    reaper_stopping = asyncio.Event()
    release = asyncio.Event()

    async def stubborn_reaper() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            reaper_stopping.set()
            await release.wait()  # takes a while to wind down
            raise

    stopped: list[bool] = []

    async def fake_stop_all() -> int:
        stopped.append(True)
        return 0

    monkeypatch.setattr(sup, "stop_all", fake_stop_all)
    sup._reaper = asyncio.create_task(stubborn_reaper())
    await asyncio.sleep(0)

    outer = asyncio.create_task(sup.shutdown())
    await asyncio.wait_for(reaper_stopping.wait(), timeout=2)
    outer.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(outer, timeout=2)
    assert stopped == []
