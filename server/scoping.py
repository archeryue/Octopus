"""Whose rows a call may touch — stated at every call, never defaulted.

Every accessor over owned rows (agents, sessions, credentials, applications,
connector installations, notifiers, schedules) and every path helper for an
account's files takes `user_id` with **no default** (multi-tenancy-gaps.md
§7.1, and the roadmap's audit of "internal helpers still called without a
user_id"). A default of None read as "every account's rows", so the cheapest
call to write was also the one that crossed accounts, and forgetting the
argument looked exactly like a deliberate background read.

Two values are legitimate:

* **The caller's account** — `ScopeUser` in a route, `session.user_id` or a
  row's owner in code acting for someone. Before the first account exists this
  is None, which matches every row, because every row is the operator's.
* **`UNSCOPED`** — code that acts on the server's behalf across accounts: the
  scheduler firing everyone's jobs, the recovery sweeps at boot, the
  delegation manager walking a chain. Each use says why on the same line
  (`# unscoped: <reason>`), and none may appear in a request handler; both are
  enforced by `tests/test_scoping_explicit.py`.

`UNSCOPED` is None at runtime — the accessors already read None as "no owner
filter". The name is for the reader and for that test: it makes a cross-account
read something written on purpose and visible in review, instead of the
absence of an argument.
"""

from __future__ import annotations

from typing import Final

UNSCOPED: Final = None
