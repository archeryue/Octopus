"""`octo` — one way in to Octopus's data (docs/plans/octo-cli.md).

A thin client over `/api/v1`. It never opens a database and does not know who
is calling: the bearer it presents decides what it sees (§2.2).

Designed for agents first (§2.4): JSON on stdout unless `--human`, errors as
JSON on stderr, exit codes that mean something, help that is asked for a noun
at a time, and pages rather than everything.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shlex
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_SERVER = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_FORBIDDEN = 4
EXIT_UNREACHABLE = 5

TIMEOUT_SECONDS = 60.0
# `--all` follows the cursor this many pages at most (200 items each).
MAX_PAGES = 100

# (status, body) for (method, url, headers, body).
Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class Unreachable(Exception):
    """The server did not answer at all."""


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message

    @property
    def exit_code(self) -> int:
        if self.status in (401, 403):
            return EXIT_FORBIDDEN
        if self.status == 404:
            return EXIT_NOT_FOUND
        if self.status in (400, 409, 422):
            return EXIT_USAGE
        return EXIT_SERVER


def urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        raise Unreachable(f"{url}: {reason}") from e


# ---------------------------------------------------------------- config


def config_path() -> Path:
    root = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(root) / "octo" / "config.json"


def read_config() -> dict[str, str]:
    try:
        data = json.loads(config_path().read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def write_config(data: dict[str, str]) -> Path:
    """Written 0600 from the first byte: the file holds a bearer."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return path


@dataclass
class Target:
    base: str
    token: str


def resolve_target(base_flag: str | None) -> Target:
    """`--base`, then `OCTO_API_BASE`, then the config file; `OCTO_TOKEN`,
    then the config file. Inside a session the environment has both."""
    cfg = read_config()
    base = base_flag or os.environ.get("OCTO_API_BASE") or cfg.get("base") or ""
    token = os.environ.get("OCTO_TOKEN") or cfg.get("token") or ""
    return Target(base=base.rstrip("/"), token=token)


# ---------------------------------------------------------------- client


class Client:
    def __init__(self, target: Target, transport: Transport = urllib_transport) -> None:
        self.target = target
        self.transport = transport

    def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        auth: bool = True,
    ) -> Any:
        if not self.target.base:
            raise ApiError(
                0,
                "No server: set OCTO_API_BASE, pass --base, or run `octo login --base URL`.",
            )
        query = {
            k: ("true" if v is True else "false" if v is False else v)
            for k, v in (params or {}).items()
            if v is not None
        }
        # doseq: a list is a repeated parameter (`--state working --state idle`).
        url = self.target.base + path + (
            f"?{urllib.parse.urlencode(query, doseq=True)}" if query else ""
        )
        headers = {"Accept": "application/json", "User-Agent": "octo"}
        if auth:
            if not self.target.token:
                raise ApiError(
                    401, "No token: set OCTO_TOKEN or run `octo login`."
                )
            headers["Authorization"] = f"Bearer {self.target.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, raw = self.transport(method, url, headers, data)
        if status == 204 or not raw:
            if status >= 400:
                raise ApiError(status, f"HTTP {status}")
            return None
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        if status >= 400:
            raise ApiError(status, _error_message(payload, status))
        return payload

    def get(self, path: str, **params: Any) -> Any:
        return self.call("GET", path, params=params)

    def pages(self, path: str, params: dict[str, Any], every: bool) -> dict[str, Any]:
        """One page, or every page when `every` — merged, so the answer has
        the same shape either way."""
        first = self.get(path, **params)
        if not every:
            return first
        items = list(first["items"])
        cursor = first.get("next_cursor")
        pages = 1
        while cursor and pages < MAX_PAGES:
            page = self.get(path, **{**params, "cursor": cursor, "limit": 200})
            items.extend(page["items"])
            cursor = page.get("next_cursor")
            pages += 1
        return {"items": items, "next_cursor": cursor}


def _error_message(payload: Any, status: int) -> str:
    if isinstance(payload, dict) and "detail" in payload:
        detail = payload["detail"]
        if isinstance(detail, list):  # pydantic's validation errors
            return "; ".join(
                f"{'.'.join(str(p) for p in d.get('loc', [])[1:]) or 'request'}: {d.get('msg')}"
                for d in detail
                if isinstance(d, dict)
            ) or f"HTTP {status}"
        return str(detail)
    if isinstance(payload, str) and payload.strip():
        return payload.strip()[:500]
    return f"HTTP {status}"


# ---------------------------------------------------------------- output


def _cell(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:,.1f}"
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    return str(v).replace("\n", " ")


def _ts(v: Any) -> str:
    """A unix timestamp as a local time, for --human."""
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    return _cell(v)


def _cols(ch: str) -> int:
    """How many terminal columns a character takes: two for East Asian wide
    and fullwidth ones (a Chinese schedule name), none for a combining mark."""
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _width(s: str) -> int:
    return sum(_cols(ch) for ch in s)


def _clip(s: str, width: int) -> str:
    """`s` cut to at most `width` columns, never through a wide character."""
    used = 0
    for i, ch in enumerate(s):
        used += _cols(ch)
        if used > width:
            return s[:i]
    return s


def _pad(s: str, width: int) -> str:
    return s + " " * (width - _width(s))


def table(rows: Sequence[dict[str, Any]], cols: Sequence[str], width: int = 60) -> str:
    """Columns aligned as a terminal draws them, so measured in columns, not
    characters."""
    if not rows:
        return "(none)"
    cells = [[_clip(_cell(r.get(c)), width) for c in cols] for r in rows]
    widths = [max(_width(c), *(_width(row[i]) for row in cells)) for i, c in enumerate(cols)]
    lines = ["  ".join(_pad(c, widths[i]) for i, c in enumerate(cols))]
    lines.append("  ".join("-" * w for w in widths))
    lines += ["  ".join(_pad(v, widths[i]) for i, v in enumerate(row)) for row in cells]
    return "\n".join(lines)


def record(obj: dict[str, Any]) -> str:
    width = max((_width(k) for k in obj), default=0)
    return "\n".join(f"{_pad(k, width)}  {_cell(v)}" for k, v in obj.items())


@dataclass
class Out:
    human: bool

    def emit(self, data: Any, render: Callable[[Any], str] | None = None) -> None:
        if self.human:
            if render is not None:
                text = render(data)
            elif isinstance(data, dict):
                text = record(data)
            else:
                text = _cell(data)
            print(text)
        else:
            print(json.dumps(data, ensure_ascii=False))


def paged(cols: Sequence[str]) -> Callable[[Any], str]:
    def render(data: Any) -> str:
        text = table(data["items"], cols)
        if data.get("next_cursor"):
            text += f"\n\nmore: --cursor {data['next_cursor']}"
        return text

    return render


# ---------------------------------------------------------------- commands

Handler = Callable[[argparse.Namespace, Client, Out], int]


def _duration(text: str) -> int:
    """`90`, `30m`, `2h`, `1d` → seconds."""
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", text)
    if not m:
        raise argparse.ArgumentTypeError(f"not a duration: {text!r} (use 90, 30m, 2h, 1d)")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def cmd_whoami(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get("/api/v1/whoami"))
    return EXIT_OK


def cmd_health(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.call("GET", "/health", auth=False))
    return EXIT_OK


def cmd_login(args: argparse.Namespace, c: Client, out: Out) -> int:
    base = (args.base or c.target.base or "").rstrip("/")
    if not base:
        raise ApiError(0, "Which server? Pass --base URL.")
    c.target = Target(base=base, token="")
    if args.token:
        token = getpass.getpass("Token: ") if sys.stdin.isatty() else sys.stdin.readline()
        token = token.strip()
    else:
        username = args.username or input("Username: ").strip()
        password = getpass.getpass("Password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        answer = c.call(
            "POST", "/api/auth/login", body={"username": username, "password": password}, auth=False
        )
        token = answer["token"]
    c.target = Target(base=base, token=token)
    me = c.get("/api/v1/whoami")
    path = write_config({"base": base, "token": token})
    out.emit({"signed_in": me, "config": str(path)})
    return EXIT_OK


def cmd_logout(args: argparse.Namespace, c: Client, out: Out) -> int:
    cfg = read_config()
    revoked = False
    if cfg.get("base") and cfg.get("token"):
        client = Client(Target(cfg["base"], cfg["token"]), c.transport)
        try:
            client.call("POST", "/api/auth/logout")
            revoked = True
        except (ApiError, Unreachable):
            revoked = False
    try:
        config_path().unlink()
        removed = True
    except FileNotFoundError:
        removed = False
    out.emit({"revoked": revoked, "config_removed": removed})
    return EXIT_OK


AGENT_COLS = ("id", "name", "backend", "model", "is_system", "archived", "active_session_count")
SESSION_COLS = ("id", "name", "agent_id", "status", "origin", "backend", "message_count", "created_at")
SCHEDULE_COLS = ("id", "name", "agent_id", "recurrence_label", "enabled", "last_run_at", "next_run_at")
BG_COLS = ("id", "status", "exit_code", "description", "command", "started_at")
LEDGER_COLS = ("session_id", "agent_name", "state", "title", "last_activity_at", "summary")
LEDGER_EVENT_COLS = ("id", "at", "kind", "text", "ref")


def cmd_agents_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"archived": args.archived or None, "limit": args.limit, "cursor": args.cursor}
    out.emit(c.pages("/api/v1/agents", params, args.all), paged(AGENT_COLS))
    return EXIT_OK


def cmd_agents_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/agents/{_q(args.agent)}"))
    return EXIT_OK


def cmd_sessions_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {
        "agent": args.agent,
        "status": args.status,
        "origin": args.origin,
        "archived": args.archived or None,
        "limit": args.limit,
        "cursor": args.cursor,
    }
    out.emit(c.pages("/api/v1/sessions", params, args.all), paged(SESSION_COLS))
    return EXIT_OK


def cmd_sessions_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/sessions/{_q(args.session)}"))
    return EXIT_OK


def _render_messages(data: Any) -> str:
    lines = []
    for m in data["items"]:
        head = f"[{m['seq']}] {m['role']}/{m['type']}"
        if m.get("tool_name"):
            head += f" {m['tool_name']}"
        body = m.get("text")
        if body is None and m.get("tool_input") is not None:
            body = json.dumps(m["tool_input"], ensure_ascii=False)
        lines.append(f"{head}: {body or ''}" + (" [cut]" if m.get("truncated") else ""))
    if data.get("has_older"):
        lines.insert(0, f"(older: --before {data['oldest_seq']})")
    if data.get("has_newer"):
        lines.append(f"(newer: --after {data['newest_seq']})")
    return "\n".join(lines) or "(no messages)"


def cmd_sessions_read(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {
        "tail": args.tail,
        "before": args.before,
        "after": args.after,
        "limit": args.limit,
        "full": args.full or None,
    }
    out.emit(c.get(f"/api/v1/sessions/{_q(args.session)}/messages", **params), _render_messages)
    return EXIT_OK


def cmd_ledger_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    agent = args.agent
    if agent is None and not args.all_agents:
        # Inside a session the picture starts at its own agent; a person's
        # starts at everything (ledger-and-agentboard.md §4.2).
        me = c.get("/api/v1/whoami")
        if me.get("kind") == "session" and me.get("agent_id"):
            agent = me["agent_id"]
    params = {
        "agent": agent,
        "state": args.state or None,
        "active": args.active or None,
        "origin": args.origin or None,
        "window": args.window,
        "q": args.q,
        "changed_since": args.changed_since,
        "limit": args.limit,
        "cursor": args.cursor,
    }
    out.emit(c.pages("/api/v1/ledger", params, args.all), paged(LEDGER_COLS))
    return EXIT_OK


def cmd_ledger_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/ledger/{_q(args.session)}"))
    return EXIT_OK


def cmd_ledger_events(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"limit": args.limit, "cursor": args.cursor}
    out.emit(
        c.pages(f"/api/v1/ledger/{_q(args.session)}/events", params, args.all),
        paged(LEDGER_EVENT_COLS),
    )
    return EXIT_OK


def _recurrence(args: argparse.Namespace) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if args.cron is not None:
        body["cron"] = args.cron
    if args.every is not None:
        body["interval_seconds"] = args.every
    if args.at is not None:
        body["run_at"] = args.at
    if args.tz is not None:
        body["timezone"] = args.tz
    return body


def cmd_schedule_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"agent": args.agent, "limit": args.limit, "cursor": args.cursor}
    out.emit(c.pages("/api/v1/schedules", params, args.all), paged(SCHEDULE_COLS))
    return EXIT_OK


def cmd_schedule_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/schedules/{_q(args.schedule)}"))
    return EXIT_OK


def cmd_schedule_create(args: argparse.Namespace, c: Client, out: Out) -> int:
    body = {
        "prompt": args.prompt,
        "name": args.name,
        "agent": args.agent,
        "session": args.session,
        "in_session": args.in_session,
        **_recurrence(args),
    }
    out.emit(c.call("POST", "/api/v1/schedules", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def cmd_schedule_update(args: argparse.Namespace, c: Client, out: Out) -> int:
    body: dict[str, Any] = {"name": args.name, "prompt": args.prompt, **_recurrence(args)}
    if args.enable:
        body["enabled"] = True
    if args.disable:
        body["enabled"] = False
    body = {k: v for k, v in body.items() if v is not None}
    out.emit(c.call("PATCH", f"/api/v1/schedules/{_q(args.schedule)}", body=body))
    return EXIT_OK


def cmd_schedule_delete(args: argparse.Namespace, c: Client, out: Out) -> int:
    c.call("DELETE", f"/api/v1/schedules/{_q(args.schedule)}")
    out.emit({"deleted": args.schedule})
    return EXIT_OK


def cmd_bg_run(args: argparse.Namespace, c: Client, out: Out) -> int:
    command = args.command[0] if len(args.command) == 1 else shlex.join(args.command)
    body = {"command": command, "description": args.description, "session": args.session}
    out.emit(c.call("POST", "/api/v1/bg", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def cmd_bg_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"session": args.session, "limit": args.limit, "cursor": args.cursor}
    out.emit(c.pages("/api/v1/bg", params, args.all), paged(BG_COLS))
    return EXIT_OK


def cmd_bg_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/bg/{_q(args.task)}", full=args.full or None))
    return EXIT_OK


def cmd_bg_cancel(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.call("POST", f"/api/v1/bg/{_q(args.task)}/cancel"))
    return EXIT_OK


def cmd_monitor_server(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get("/api/v1/monitor/server"))
    return EXIT_OK


def _render_overview(data: Any) -> str:
    parts = [f"last {data['window']}"]
    for key in ("counts", "turns", "errors", "resources"):
        rows = data.get(key) or []
        parts.append(f"\n{key}\n" + (table(rows, list(rows[0])) if rows else "(nothing recorded)"))
    return "\n".join(parts)


def cmd_monitor_overview(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get("/api/v1/monitor/overview", window=args.window), _render_overview)
    return EXIT_OK


def cmd_monitor_report(args: argparse.Namespace, c: Client, out: Out) -> int:
    def render(data: Any) -> str:
        rows = data["rows"]
        head = f"{data['report']} — last {data['window']}\n"
        return head + (table(rows, list(rows[0])) if rows else "(nothing recorded)")

    out.emit(
        c.get(f"/api/v1/monitor/reports/{_q(args.name)}", window=args.window), render
    )
    return EXIT_OK


def cmd_monitor_events(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {
        "window": args.window,
        "kind": args.kind,
        "ok": args.ok,
        "error_code": args.error_code,
        "failed": True if args.failed else None,
        "route": args.route,
        "exclude_route": args.exclude_route,
        "long_poll": False if args.no_long_poll else None,
        "session": args.session,
        "limit": args.limit,
        "cursor": args.cursor,
    }

    def render(data: Any) -> str:
        rows = [{**r, "ts": _ts(r["ts"])} for r in data["items"]]
        return paged(("ts", "kind", "ok", "error_code", "duration_ms", "detail"))(
            {**data, "items": rows}
        )

    out.emit(c.get("/api/v1/monitor/events", **params), render)
    return EXIT_OK


def cmd_monitor_samples(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"window": args.window, "metric": args.metric, "limit": args.limit, "cursor": args.cursor}

    def render(data: Any) -> str:
        rows = [{**r, "ts": _ts(r["ts"])} for r in data["items"]]
        return paged(("ts", "metric", "value", "labels"))({**data, "items": rows})

    out.emit(c.get("/api/v1/monitor/samples", **params), render)
    return EXIT_OK


def cmd_monitor_logs(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {
        "window": args.window,
        "level": args.level,
        "logger": args.logger,
        "contains": args.contains,
        "after": args.after,
        "limit": args.limit,
    }

    def render(data: Any) -> str:
        lines = [
            f"{_ts(r['ts'])} {r['level']} {r['logger']}: {r['message']}" for r in data["items"]
        ]
        if data.get("more"):
            lines.insert(0, "(more matched; these are the newest)")
        return "\n".join(lines) or f"(nothing since {data['server_started_at']})"

    out.emit(c.get("/api/v1/monitor/logs", **params), render)
    return EXIT_OK


# ---------------------------------------------------------------- parser

ROOT_HELP = """\
octo — one way in to Octopus's data.

Inside an Octopus session it is already signed in as that session
(OCTO_TOKEN, OCTO_API_BASE). Elsewhere: `octo login --base URL`.

Output is JSON unless --human. Exit codes: 0 ok, 1 server error, 2 usage,
3 not found, 4 not allowed, 5 server unreachable.

Ask a noun for its verbs: `octo sessions --help`."""


def _paging(p: argparse.ArgumentParser) -> None:
    p.add_argument("--limit", type=int, default=None, help="Items per page (max 200)")
    p.add_argument("--cursor", help="`next_cursor` from the previous page")
    p.add_argument("--all", action="store_true", help="Follow every page")


def _window(p: argparse.ArgumentParser, default: str = "24h") -> None:
    p.add_argument("--window", default=default, help=f"How far back: 30m, 24h, 7d (default {default})")


def _schedule_recurrence(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cron", help='5-field crontab, e.g. "0 9 * * 1-5"')
    p.add_argument("--every", type=_duration, metavar="DURATION", help="Every N: 90, 30m, 2h, 1d")
    p.add_argument("--at", metavar="ISO", help="Once, at this time: 2026-12-24T09:00")
    p.add_argument("--tz", help="Time zone for --cron / --at, e.g. America/Los_Angeles")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--human", action="store_true", default=argparse.SUPPRESS, help="Tables instead of JSON")
    common.add_argument("--base", default=argparse.SUPPRESS, help="Server URL (default: OCTO_API_BASE)")

    root = argparse.ArgumentParser(
        prog="octo",
        description=ROOT_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    nouns = root.add_subparsers(dest="noun", metavar="<noun>", required=True)

    def leaf(group: Any, name: str, handler: Handler, help_text: str) -> argparse.ArgumentParser:
        p = group.add_parser(name, help=help_text, description=help_text, parents=[common])
        p.set_defaults(handler=handler)
        return p

    def noun(name: str, help_text: str) -> Any:
        p = nouns.add_parser(name, help=help_text, description=help_text, parents=[common])
        return p.add_subparsers(dest="verb", metavar="<verb>", required=True)

    leaf(nouns, "whoami", cmd_whoami, "Who this token is, its scopes, and the server's build")
    leaf(nouns, "health", cmd_health, "The server's /health, no token needed (any --base)")
    p = leaf(nouns, "login", cmd_login, "Sign in and save the token in ~/.config/octo/config.json")
    p.add_argument("--username")
    p.add_argument("--token", action="store_true", help="Paste a token instead (read from a prompt or stdin)")
    leaf(nouns, "logout", cmd_logout, "Revoke the saved token and forget it")

    v = noun("agents", "The account's agents")
    p = leaf(v, "list", cmd_agents_list, "List agents, newest first")
    p.add_argument("--archived", action="store_true", help="Include archived agents")
    _paging(p)
    p = leaf(v, "show", cmd_agents_show, "One agent in full")
    p.add_argument("agent", help="An id or an exact name")

    v = noun("sessions", "Sessions and their transcripts")
    p = leaf(v, "list", cmd_sessions_list, "List sessions, newest first")
    p.add_argument("--agent", help="An agent's id or exact name")
    p.add_argument("--status", choices=["idle", "running", "waiting_approval"])
    p.add_argument("--origin", help="user, schedule, delegation, fork, application, app")
    p.add_argument("--archived", action="store_true", help="Include archived sessions")
    _paging(p)
    p = leaf(v, "show", cmd_sessions_show, "One session's details")
    p.add_argument("session")
    p = leaf(v, "read", cmd_sessions_read, "Read a session's transcript (the newest messages by default)")
    p.add_argument("session")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--tail", type=int, help="The newest N messages")
    which.add_argument("--before", type=int, metavar="SEQ", help="Messages before this seq")
    which.add_argument("--after", type=int, metavar="SEQ", help="Messages after this seq")
    p.add_argument("--limit", type=int, default=None, help="At most this many (max 200)")
    p.add_argument("--full", action="store_true", help="Do not cut long text and tool input")

    v = noun(
        "ledger",
        "The Ledger: every session's work across the account's agents — what it is, "
        "its state, what it last did",
    )
    p = leaf(
        v,
        "list",
        cmd_ledger_list,
        "Work, most recently active first (inside a session: its own agent's, unless --all-agents)",
    )
    who = p.add_mutually_exclusive_group()
    who.add_argument("--agent", help="An agent's id or exact name")
    who.add_argument("--all-agents", action="store_true", help="Every agent this caller may see")
    p.add_argument("--active", action="store_true", help="Only work in flight: working or needs_you")
    p.add_argument(
        "--state", action="append", choices=["working", "needs_you", "idle", "archived"],
        help="Repeatable",
    )
    p.add_argument(
        "--origin", action="append",
        choices=["user", "schedule", "delegation", "fork", "application", "app"],
        help="Repeatable",
    )
    p.add_argument("--window", help="Active within: 30m, 24h, 7d")
    p.add_argument("--q", help="Text in the title, summary or last prompt")
    p.add_argument("--changed-since", metavar="AS_OF", help="Only what changed after an earlier answer's as_of")
    _paging(p)
    p = leaf(v, "show", cmd_ledger_show, "One session's item: summary, last prompt, files touched, counts")
    p.add_argument("session")
    p = leaf(v, "events", cmd_ledger_events, "One session's timeline, newest first")
    p.add_argument("session")
    _paging(p)

    v = noun("schedule", "Schedules")
    p = leaf(v, "list", cmd_schedule_list, "List schedules, with last and next run")
    p.add_argument("--agent", help="An agent's id or exact name")
    _paging(p)
    p = leaf(v, "show", cmd_schedule_show, "One schedule")
    p.add_argument("schedule")
    p = leaf(
        v,
        "create",
        cmd_schedule_create,
        "Create a schedule: --prompt and exactly one of --cron, --every, --at",
    )
    p.add_argument("--prompt", required=True, help="What the agent is told each time it fires")
    p.add_argument("--name")
    p.add_argument("--agent", help="Whose schedule (inside a session: its own agent, the default)")
    _schedule_recurrence(p)
    where = p.add_mutually_exclusive_group()
    where.add_argument("--in-session", action="store_true", help="Fires land in this session (inside a session)")
    where.add_argument("--session", help="Fires land in this session of the agent's")
    p = leaf(v, "update", cmd_schedule_update, "Change a schedule; a new recurrence replaces the old one")
    p.add_argument("schedule")
    p.add_argument("--prompt")
    p.add_argument("--name")
    _schedule_recurrence(p)
    on_off = p.add_mutually_exclusive_group()
    on_off.add_argument("--enable", action="store_true")
    on_off.add_argument("--disable", action="store_true")
    p = leaf(v, "delete", cmd_schedule_delete, "Delete a schedule")
    p.add_argument("schedule")

    v = noun("bg", "Background tasks: a command whose result comes back to the session as a turn")
    p = leaf(v, "run", cmd_bg_run, "Start a command in the background")
    p.add_argument("command", nargs="+", help='The command, e.g. "pytest -q"')
    p.add_argument("--description", help="A short label for it")
    p.add_argument("--session", help="Whose task (inside a session: its own, the default)")
    p = leaf(v, "list", cmd_bg_list, "A session's tasks, newest first")
    p.add_argument("--session", help="Inside a session: its own, the default")
    _paging(p)
    p = leaf(v, "show", cmd_bg_show, "A task with the end of its output")
    p.add_argument("task")
    p.add_argument("--full", action="store_true", help="All of its output")
    p = leaf(v, "cancel", cmd_bg_cancel, "Stop a running task")
    p.add_argument("task")

    v = noun("monitor", "What the server knows about itself (admin)")
    leaf(v, "server", cmd_monitor_server, "Release, uptime, passive, draining")
    p = leaf(v, "overview", cmd_monitor_overview, "Activity, turns, errors and resources at a glance")
    _window(p)
    p = leaf(v, "report", cmd_monitor_report, "A canned report")
    p.add_argument("name", help="turns, errors, latency, http, connectors, schedules, resources")
    _window(p)
    p = leaf(v, "events", cmd_monitor_events, "Raw events, newest first")
    _window(p)
    p.add_argument("--kind", help="http, turn, turn_interrupt, delegation, schedule_fire, connector_call, …")
    p.add_argument("--ok", type=lambda s: s.lower() in ("1", "true", "yes"), metavar="BOOL")
    p.add_argument("--failed", action="store_true", help="Only rows that failed or carry an error code")
    p.add_argument("--error-code", help="e.g. 404")
    p.add_argument("--route", metavar="GLOB", help="http routes matching, e.g. '/api/sessions/*'")
    p.add_argument("--exclude-route", metavar="GLOB", help="Leave out http routes matching, e.g. '/mcp/*'")
    p.add_argument("--no-long-poll", action="store_true", help="Leave out long-polls")
    p.add_argument("--session")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--cursor")
    p = leaf(v, "samples", cmd_monitor_samples, "Raw gauge samples, newest first")
    _window(p)
    p.add_argument("--metric", help="server_pss_mb, engine_pss_mb, engine_process_count, db_size_mb, …")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--cursor")
    p = leaf(v, "logs", cmd_monitor_logs, "The server's own log since it started, oldest first")
    _window(p)
    p.add_argument("--level", default="info", help="The lowest level shown: debug, info, warning, error")
    p.add_argument("--logger", help="A logger and its children, e.g. server.scheduler")
    p.add_argument("--contains", help="Case-insensitive text the message contains")
    p.add_argument("--after", type=int, metavar="SEQ", help="Only records after this seq")
    p.add_argument("--limit", type=int, default=None, help="At most this many (max 2000)")

    return root


def main(argv: Sequence[str] | None = None, transport: Transport = urllib_transport) -> int:
    args = build_parser().parse_args(argv)
    human = bool(getattr(args, "human", False))
    out = Out(human=human)
    client = Client(resolve_target(getattr(args, "base", None)), transport)
    if args.noun == "login":
        args.base = getattr(args, "base", None)
    try:
        return int(args.handler(args, client, out))
    except ApiError as e:
        code = EXIT_USAGE if e.status == 0 else e.exit_code
        _fail(human, e.status, e.message)
        return code
    except Unreachable as e:
        _fail(human, None, f"server unreachable: {e}")
        return EXIT_UNREACHABLE
    except KeyboardInterrupt:
        return 130


def _fail(human: bool, status: int | None, message: str) -> None:
    if human:
        print(f"octo: {message}", file=sys.stderr)
    else:
        print(json.dumps({"error": {"status": status, "message": message}}), file=sys.stderr)
