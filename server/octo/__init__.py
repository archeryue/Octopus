"""`octox` — the Octopus client (docs/plans/octo-cli.md §2, §7.3).

Standard library only, and nothing from the server: a client imports in tens
of milliseconds and runs on any Python 3.10+, which is what an agent calling
it a dozen times a turn, and a VM image without the server, both need.
"""
