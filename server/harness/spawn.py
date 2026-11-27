"""The one place a model CLI process is started.

Both a turn (`HarnessRun.start`) and a one-shot (`Harness.run_oneshot`) start
their CLI through `spawn_cli`, so there is exactly one seam to hold. The test
suite holds it: a hermetic test that reaches it fails, because a test that is
supposed to touch nothing outside itself had been starting a real `claude` —
against whatever port the shell it ran in pointed at (tests/conftest.py).
"""

from __future__ import annotations

import asyncio
from typing import Any


async def spawn_cli(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(*argv, **kwargs)
