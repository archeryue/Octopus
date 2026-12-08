"""The MCP tool namespaces we hand the CLI: one per connector kind.

Each lives in `connectors/` and is served by the FastAPI app itself, mounted at
`/mcp/<kind>` over streamable-HTTP; the harness points the CLI at those URLs in
the config it renders per turn (`server/mcp_http.py`, polish-2026-09.md §4 B1).
They were stdio subprocesses until then, which is why the bodies talk to the
rest of Octopus over loopback HTTP rather than by calling a manager directly.

Octopus's own interface — background tasks, schedules, delegation, questions,
artifacts, apps — is `octox` over `/api/v1`, not MCP (octo-cli.md §8).
"""
