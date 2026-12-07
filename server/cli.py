"""CLI entry point for Octopus: serve (default) and handoff subcommands."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path


def get_project_dir(cwd: str | None = None) -> Path:
    """Return the Claude Code project directory for the given (or current) cwd."""
    if cwd is None:
        cwd = str(Path.cwd())
    escaped = cwd.replace("/", "-").replace("\\", "-")
    return Path.home() / ".claude" / "projects" / escaped


def discover_sessions(project_dir: Path) -> list[dict]:
    """Find JSONL session files and return basic info about each."""
    if not project_dir.is_dir():
        return []

    sessions = []
    for jsonl_path in sorted(project_dir.glob("*.jsonl")):
        session_id = jsonl_path.stem
        preview = _get_session_preview(jsonl_path)
        sessions.append({
            "session_id": session_id,
            "path": jsonl_path,
            "preview": preview,
        })
    return sessions


def _get_session_preview(path: Path) -> str:
    """Extract first user message from a JSONL file as a preview."""
    try:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if data.get("type") != "user":
                    continue
                message = data.get("message", {})
                content = message.get("content")
                if isinstance(content, str):
                    return content[:100]
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            return block.get("text", "")[:100]
    except OSError:
        pass
    return "(no preview)"


def build_import_payload(
    jsonl_path: Path, name: str | None = None
) -> dict:
    """Parse a Claude Code JSONL file (via the claude harness's transcript
    codec) and build the import API payload. Handoff reads Claude's on-disk
    JSONL, so the codec is always the claude-code harness's."""
    from .harness import get_harness

    parsed = get_harness("claude-code").transcript_codec.parse_file(str(jsonl_path))
    meta = parsed.metadata

    return {
        "name": name or f"Handoff: {(meta.first_user_message or 'session')[:60]}",
        "working_dir": meta.cwd,
        "claude_session_id": meta.session_id,
        "messages": [msg.model_dump(exclude_none=True) for msg in parsed.messages],
    }


def do_handoff(args: argparse.Namespace) -> None:
    """Execute the handoff subcommand."""
    server = args.server.rstrip("/")
    token = args.token

    # Determine project dir
    project_dir = Path(args.project_dir) if args.project_dir else get_project_dir()

    if args.session_id:
        jsonl_path = project_dir / f"{args.session_id}.jsonl"
        if not jsonl_path.exists():
            print(f"Error: Session file not found: {jsonl_path}", file=sys.stderr)
            sys.exit(1)
    else:
        # Discover and let user pick
        sessions = discover_sessions(project_dir)
        if not sessions:
            print(f"No sessions found in {project_dir}", file=sys.stderr)
            sys.exit(1)

        print(f"Found {len(sessions)} session(s) in {project_dir}:\n")
        for i, s in enumerate(sessions, 1):
            print(f"  {i}. {s['session_id'][:12]}...  {s['preview']}")
        print()

        try:
            choice = input(f"Select session (1-{len(sessions)}): ").strip()
            idx = int(choice) - 1
            if idx < 0 or idx >= len(sessions):
                raise ValueError
        except (ValueError, EOFError, KeyboardInterrupt):
            print("\nAborted.", file=sys.stderr)
            sys.exit(1)

        jsonl_path = sessions[idx]["path"]

    # Build payload
    payload = build_import_payload(jsonl_path, name=args.name)
    msg_count = len(payload["messages"])
    print(f"Importing session with {msg_count} messages...")

    # POST to server
    url = f"{server}/api/sessions/import"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            print(f"Session imported: {result['id']}")
            print(f"  Name: {result['name']}")
            print(f"  Messages: {result['message_count']}")
            print(f"  URL: {server}/sessions/{result['id']}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"Error: HTTP {e.code} — {body}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError:
        print(f"Error: Could not connect to {server}", file=sys.stderr)
        print("  Is the Octopus server running? Start it with:", file=sys.stderr)
        print("    octopus serve", file=sys.stderr)
        print("  Or with Cloudflare Tunnel:", file=sys.stderr)
        print("    octopus serve --tunnel", file=sys.stderr)
        sys.exit(1)


def do_pull(args: argparse.Namespace) -> None:
    """Execute the pull subcommand — fetch a session from Octopus and write as JSONL."""
    from .harness import get_harness
    from .models import MessageContent

    server = args.server.rstrip("/")
    token = args.token
    session_id = args.session_id

    # Fetch session from server
    url = f"{server}/api/sessions/{session_id}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )

    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"Error: HTTP {e.code} — {body}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"Error: Could not connect to {server} — {e.reason}", file=sys.stderr)
        sys.exit(1)

    # Only harnesses with a transcript codec can be written to disk (Claude
    # Code JSONL). A Codex session has no on-disk transcript format → say so.
    backend = data.get("backend") or "claude-code"
    harness = get_harness(backend)
    if not harness.can_export:
        print(
            f"Error: pull isn't supported for the {backend} harness — it has no "
            "on-disk transcript format.",
            file=sys.stderr,
        )
        sys.exit(1)

    claude_session_id = data.get("claude_session_id")
    if not claude_session_id:
        import uuid
        claude_session_id = str(uuid.uuid4())
        print(f"Note: No claude_session_id on server — generated {claude_session_id}")

    working_dir = args.cwd or data.get("working_dir") or str(Path.cwd())
    messages = [MessageContent(**msg) for msg in data.get("messages", [])]

    if not messages:
        print("Warning: Session has no messages.", file=sys.stderr)

    # Determine output path
    project_dir = Path(args.project_dir) if args.project_dir else get_project_dir(working_dir)
    out_path = project_dir / f"{claude_session_id}.jsonl"

    harness.transcript_codec.write_file(
        str(out_path), messages, claude_session_id, working_dir
    )

    msg_count = len(messages)
    print(f"Pulled session with {msg_count} messages → {out_path}")
    print(f"\nResume with:\n  claude --resume {claude_session_id}")


def do_serve(args: argparse.Namespace) -> None:
    """Execute the serve subcommand (default)."""
    dist_index = Path(__file__).resolve().parent.parent / "web" / "dist" / "index.html"
    if not dist_index.exists():
        print(
            "Warning: Built frontend not found (web/dist/index.html).\n"
            "  The API will work, but no UI will be served.\n"
            "  Run `cd web && bun run build` to build the frontend.\n"
        )

    # CLI --tunnel flag overrides config if explicitly set.
    # We set the env var (not the Settings object) so the value survives
    # uvicorn's reload, which re-imports the module and creates a fresh Settings().
    if getattr(args, "tunnel", None) is not None:
        import os
        os.environ["OCTOPUS_ENABLE_TUNNEL"] = str(args.tunnel).lower()

    from .main import run
    run()


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="octopus",
        description="Octopus — remote Claude Code controller",
    )
    subparsers = parser.add_subparsers(dest="command")

    # serve (default)
    serve_parser = subparsers.add_parser("serve", help="Start the Octopus server")
    serve_parser.add_argument(
        "--tunnel",
        action="store_true",
        default=None,
        help="Enable Cloudflare Tunnel for public HTTPS access",
    )

    # handoff
    handoff_parser = subparsers.add_parser(
        "handoff", help="Import a local Claude Code session"
    )
    handoff_parser.add_argument(
        "--session-id",
        help="Claude Code session UUID (skips interactive selection)",
    )
    handoff_parser.add_argument(
        "--project-dir",
        help="Path to Claude Code project directory (default: auto-detect from cwd)",
    )
    handoff_parser.add_argument(
        "--server",
        default="http://localhost:8000",
        help="Octopus server URL (default: http://localhost:8000)",
    )
    handoff_parser.add_argument(
        "--token",
        default="changeme",
        help="Auth token for the Octopus server",
    )
    handoff_parser.add_argument(
        "--name",
        help="Name for the imported session",
    )

    # pull
    pull_parser = subparsers.add_parser(
        "pull", help="Pull a session from Octopus and write as Claude Code JSONL"
    )
    pull_parser.add_argument(
        "session_id",
        help="Octopus session ID to pull",
    )
    pull_parser.add_argument(
        "--server",
        default="http://localhost:8000",
        help="Octopus server URL (default: http://localhost:8000)",
    )
    pull_parser.add_argument(
        "--token",
        default="changeme",
        help="Auth token for the Octopus server",
    )
    pull_parser.add_argument(
        "--project-dir",
        help="Path to Claude Code project directory (default: auto-detect from working_dir)",
    )
    pull_parser.add_argument(
        "--cwd",
        help="Override the working directory stored in the session",
    )

    history_parser = subparsers.add_parser(
        "history",
        help="Move session history between the runtimes and the legacy table",
        description=(
            "Session history lives in each account's runtime (runtime-providers.md "
            "§14); the site database's `messages` table is kept as the way back to "
            "an older build. Run with the server stopped."
        ),
    )
    history_parser.add_argument(
        "action",
        choices=["rollback", "drop-legacy"],
        help=(
            "rollback: write every runtime row the legacy table lacks back into it, "
            "before starting a build from before runtime history. "
            "drop-legacy: delete the legacy rows already in their runtimes, once "
            "no rollback is wanted."
        ),
    )

    runtime_parser = subparsers.add_parser(
        "runtime",
        help="Serve this box as a runtime over the wire protocol",
        description=(
            "Serve this box's LocalRuntime over the runtime-2.0 wire protocol "
            "(runtime-providers.md §15), for an Octopus server configured with "
            "runtime_provider = remote."
        ),
    )
    runtime_parser.add_argument("action", choices=["serve"])
    runtime_parser.add_argument("--host", default="127.0.0.1")
    runtime_parser.add_argument("--port", type=int, default=8100)
    runtime_parser.add_argument(
        "--token-file", help="File holding the token clients present (else OCTOPUS_RUNTIME_TOKEN)"
    )
    runtime_parser.add_argument(
        "--dial-host",
        help="Host the Octopus server reaches exposed ports at (default: the runtime's own answer)",
    )

    monitor_parser = subparsers.add_parser(
        "monitor",
        help="Read what the server has recorded about itself",
        description=(
            "Canned reports over octopus-metrics.db. The data is plain SQLite, "
            "so anything not listed here is a sqlite3 query away."
        ),
    )
    monitor_parser.add_argument(
        "report",
        nargs="?",
        default="overview",
        help="overview (default), turns, errors, latency, connectors, schedules, resources, http",
    )
    monitor_parser.add_argument(
        "--since",
        default="7d",
        metavar="WINDOW",
        help="How far back to look: 30m, 24h, 7d (default 7d)",
    )

    return parser


def do_monitor(args) -> None:
    """Print one report as an aligned table.

    Formatting lives here rather than in `monitor/query.py` so the same
    functions serve the API without carrying presentation with them.
    """
    import asyncio
    import os

    import aiosqlite

    from .config import settings
    from .monitor import query

    async def run() -> int:
        if not os.path.exists(settings.metrics_db_path):
            print(f"No metrics file yet at {settings.metrics_db_path}.")
            print("It is created when the server starts; give it a few minutes of traffic.")
            return 1
        conn = await aiosqlite.connect(
            f"file:{settings.metrics_db_path}?mode=ro", uri=True
        )
        try:
            if args.report == "overview":
                data = await query.overview(conn, args.since)
                print(f"Octopus — last {data['window']}\n")
                _table("activity", data["counts"])
                _table("turns", data["turns"])
                _table("top errors", data["errors"])
                _table("resources", data["resources"])
                return 0
            fn = query.REPORTS.get(args.report)
            if fn is None:
                print(f"Unknown report {args.report!r}.")
                print("Available: overview, " + ", ".join(sorted(query.REPORTS)))
                return 2
            rows = await fn(conn, args.since)
            print(f"{args.report} — last {args.since}\n")
            _table(args.report, rows)
            return 0
        finally:
            await conn.close()

    raise SystemExit(asyncio.run(run()))


def _table(title: str, rows) -> None:
    """Minimal aligned table. Empty is stated rather than shown as blank, so
    "nothing recorded" never reads as "nothing wrong"."""
    if not rows:
        print(f"  {title}: (nothing recorded in this window)\n")
        return
    cols = list(rows[0].keys())
    widths = {
        c: max(len(str(c)), *(len(_fmt(r.get(c))) for r in rows)) for c in cols
    }
    print(f"  {title}")
    print("    " + "  ".join(str(c).ljust(widths[c]) for c in cols))
    print("    " + "  ".join("-" * widths[c] for c in cols))
    for r in rows:
        print("    " + "  ".join(_fmt(r.get(c)).ljust(widths[c]) for c in cols))
    print()


def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.1f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def _server_answers(port: int) -> bool:
    """Does an Octopus answer `/health` on this box's `port`?"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def do_history(args: argparse.Namespace) -> int:
    """`octopus history rollback|drop-legacy` (runtime-providers.md §14).

    Both are for a stopped server: a running one goes on appending to its
    runtimes' history while this copies, and what it appended after the copy
    would be missing from the result.
    """
    import asyncio

    from .config import settings
    from .database import Database
    from .runtime import get_runtime

    if _server_answers(settings.port):
        print(
            f"An Octopus server is answering on port {settings.port}. Stop it first: "
            "history it writes while this runs would not be included."
        )
        return 1

    async def run() -> int:
        rt = get_runtime()
        await rt.start()
        # `initialize` migrates whatever legacy rows are not yet in a runtime,
        # so both operations start from every row being in its runtime.
        db = Database(settings.db_path)
        try:
            await db.initialize()
            if args.action == "rollback":
                added = await db.rollback_history()
                total = sum(added.values())
                print(
                    f"Wrote {total:,} message(s) of {len(added):,} session(s) back into the "
                    f"legacy table of {settings.db_path}. A build from before runtime "
                    "history now finds every conversation; the runtime copies are kept, "
                    "so upgrading again moves nothing twice."
                )
            else:
                dropped = await db.drop_legacy_history()
                print(
                    f"Deleted {dropped:,} legacy message row(s) already in their runtimes. "
                    "Rolling back to a build before runtime history now needs "
                    "`octopus history rollback` first."
                )
            return 0
        finally:
            await db.close()
            await rt.shutdown()

    return asyncio.run(run())


def do_runtime_serve(args: argparse.Namespace) -> int:
    """`octopus runtime serve`: this box's LocalRuntime, served over the
    runtime-2.0 wire protocol (runtime-providers.md §15) — what a server with
    `runtime_provider = "remote"` connects to.

    The token is read from `--token-file` or `OCTOPUS_RUNTIME_TOKEN`, never
    from the command line, where every user on the box could read it in `ps`.
    """
    import uvicorn

    from .config import settings
    from .runtime.local import LocalRuntime
    from .runtime.remote_server import RuntimeServer

    if args.token_file:
        with open(args.token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
    else:
        token = settings.runtime_token
    if not token:
        print("No token: pass --token-file or set OCTOPUS_RUNTIME_TOKEN.")
        return 2
    server = RuntimeServer(LocalRuntime(), token=token, dial_host=args.dial_host)
    uvicorn.run(server.app, host=args.host, port=args.port, log_level="info")
    return 0


def main() -> None:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args()

    if args.command is None or args.command == "serve":
        do_serve(args)
    elif args.command == "handoff":
        do_handoff(args)
    elif args.command == "pull":
        do_pull(args)
    elif args.command == "monitor":
        do_monitor(args)
    elif args.command == "history":
        raise SystemExit(do_history(args))
    elif args.command == "runtime":
        raise SystemExit(do_runtime_serve(args))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
