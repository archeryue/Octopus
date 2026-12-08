"""The environment a process gets when it runs on an agent's behalf.

A model CLI, and every shell command an agent runs through it or through
`bg_run`, used to inherit the server's whole environment. That includes the
server's own configuration — `OCTOPUS_AUTH_TOKEN`, `OCTOPUS_MASTER_KEY_FILE`,
the database path, OAuth client secrets — so an agent could print the key
that encrypts every stored secret (multi-tenancy-gaps.md, "worth cheap
hardening").

Everything the server is configured with is named `OCTOPUS_*` (pydantic's
`env_prefix`), so that prefix is what is withheld. The rest passes through on
purpose: an agent works in the operator's shell, and its tools need the
operator's `PATH`, proxies, locale, toolchains and the CLIs' own variables
(`ANTHROPIC_*`, `CLAUDE_*`, `CODEX_*`). An allowlist would have to guess every
one of those and break the first agent whose tool needed a variable nobody
listed; application backends, which run code the operator did not write,
keep their minimal allowlist (`app_backends.script_env`).

What a process legitimately needs from Octopus — a credential, a scope bearer,
the memory dir — is added by the harness after this, under its own names.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

WITHHELD_PREFIX = "OCTOPUS_"

# Where the `octox` shim lives in this install (octo-cli.md §7.3). It is put
# first on an agent's PATH, so `octox` is found whatever the operator's PATH
# holds — and it is a directory with nothing else in it, so putting it first
# shadows nothing.
OCTO_BIN_DIR = str(Path(__file__).resolve().parent / "octo" / "bin")


def agent_path(path: str | None) -> str:
    """`path` with the `octox` shim's directory first, once."""
    dirs = [d for d in (path or "").split(os.pathsep) if d and d != OCTO_BIN_DIR]
    return os.pathsep.join([OCTO_BIN_DIR, *dirs])


def agent_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if not k.startswith(WITHHELD_PREFIX)}
    env["PATH"] = agent_path(env.get("PATH"))
    return env
