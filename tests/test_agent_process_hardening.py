"""What an agent's processes can see of the server (multi-tenancy-gaps.md,
"worth cheap hardening"), and what the server writes about them."""

from __future__ import annotations

import json

import pytest

from server.child_env import OCTO_BIN_DIR, agent_env
from server.harness.run import loggable_argv


def test_the_servers_configuration_is_withheld_and_the_shell_is_not():
    env = agent_env({
        "OCTOPUS_AUTH_TOKEN": "secret", "OCTOPUS_MASTER_KEY_FILE": "/k",
        "OCTOPUS_DB_PATH": "/db", "PATH": "/usr/bin", "HOME": "/h",
        "ANTHROPIC_API_KEY": "user-own", "GOPATH": "/go", "HTTPS_PROXY": "p",
    })
    assert not any(k.startswith("OCTOPUS_") for k in env)
    # The shell's PATH is kept, with `octox`'s shim in front (octo-cli.md §7.4).
    assert env == {"PATH": f"{OCTO_BIN_DIR}:/usr/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "user-own",
                   "GOPATH": "/go", "HTTPS_PROXY": "p"}


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
def test_a_cli_turn_gets_no_server_secret(backend, monkeypatch):
    """A profile names only what the turn adds; the operator's shell is the
    runtime's `agent` base (runtime-providers.md §4), laid under it at exec —
    so neither the server's configuration nor a copy of its environment is in
    what the profile hands over."""
    from server.harness import get_harness
    from server.harness.profile import TurnContext

    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "the-install-token")
    monkeypatch.setenv("OCTOPUS_MASTER_KEY_FILE", "/srv/master.key")
    monkeypatch.setenv("SOME_TOOL_HOME", "/opt/tool")
    profile = get_harness(backend).profile
    ctx = TurnContext(
        prompt="hi", working_dir="/tmp", resume_id=None, system_prompt="s", model=None,
        tool_allow=None, tool_deny=None, mcp_servers=[], credential=None,
    )
    _argv, kwargs = profile.build_turn_argv(ctx)
    assert "OCTOPUS_AUTH_TOKEN" not in kwargs["env"]
    assert "OCTOPUS_MASTER_KEY_FILE" not in kwargs["env"]
    assert "SOME_TOOL_HOME" not in kwargs["env"], "the profile copied the server's environment"


def test_the_spawn_log_carries_no_bearer():
    config = json.dumps({"mcpServers": {"bg": {"type": "http", "url": "http://x/mcp",
                         "headers": {"Authorization": "Bearer s1..u1.1795.abcdef0123456789"}}}})
    logged = loggable_argv(["claude", "--mcp-config", config, "--append-system-prompt", "x" * 5000])
    joined = " ".join(logged)
    assert "abcdef0123456789" not in joined
    assert "Bearer [redacted]" in joined
    assert len(logged[3]) < 300, "the system prompt is logged in full"
