"""`octox` — one way in to Octopus's data (docs/plans/octo-cli.md).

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
import uuid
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
# An app's tool waits for the app's backend to start (once) and then up to
# 60 s for the tool itself (`app_tools.CALL_TIMEOUT`); this is that, with room.
APP_TOOL_TIMEOUT_SECONDS = 150.0
# `--all` follows the cursor this many pages at most (200 items each).
MAX_PAGES = 100

# (status, body) for (method, url, headers, body, timeout=seconds).
Transport = Callable[..., tuple[int, bytes]]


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
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float = TIMEOUT_SECONDS,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        raise Unreachable(f"{url}: {reason}") from e


# ---------------------------------------------------------------- config


def _config_root() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"))


def config_path() -> Path:
    return _config_root() / "octox" / "config.json"


def legacy_config_path() -> Path:
    """Where `octo login` saved the token while the command was still called
    `octo` (octo-cli.md §8.9)."""
    return _config_root() / "octo" / "config.json"


def _adopt_legacy_config() -> None:
    """Move a sign-in saved under the old name to the new one, once. A rename
    keeps the file's 0600 mode; an existing new file always wins."""
    old, new = legacy_config_path(), config_path()
    if new.exists() or not old.is_file():
        return
    try:
        new.parent.mkdir(parents=True, exist_ok=True)
        os.replace(old, new)
    except OSError:
        return
    try:
        old.parent.rmdir()
    except OSError:
        pass


def read_config() -> dict[str, str]:
    _adopt_legacy_config()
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
        raw: tuple[bytes, str] | None = None,
        auth: bool = True,
        timeout: float = TIMEOUT_SECONDS,
    ) -> Any:
        if not self.target.base:
            raise ApiError(
                0,
                "No server: set OCTO_API_BASE, pass --base, or run `octox login --base URL`.",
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
        headers = {"Accept": "application/json", "User-Agent": "octox"}
        if auth:
            if not self.target.token:
                raise ApiError(
                    401, "No token: set OCTO_TOKEN or run `octox login`."
                )
            headers["Authorization"] = f"Bearer {self.target.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif raw is not None:
            # A body already encoded, with its own type: a multipart upload.
            data, headers["Content-Type"] = raw
        status, answer = self.transport(method, url, headers, data, timeout=timeout)
        if status == 204 or not answer:
            if status >= 400:
                raise ApiError(status, f"HTTP {status}")
            return None
        try:
            payload = json.loads(answer)
        except ValueError:
            payload = answer.decode("utf-8", "replace")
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
    removed = False
    for path in (config_path(), legacy_config_path()):
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            pass
    out.emit({"revoked": revoked, "config_removed": removed})
    return EXIT_OK


AGENT_COLS = ("id", "name", "backend", "model", "is_system", "archived", "active_session_count")
SESSION_COLS = ("id", "name", "agent_id", "status", "origin", "backend", "message_count", "created_at")
SCHEDULE_COLS = ("id", "name", "agent_id", "recurrence_label", "enabled", "notify", "last_run_at", "next_run_at")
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


USAGE_GROUP_COLS = ("label", "cost_usd", "input_tokens", "cache_read_tokens", "output_tokens", "last_at")
USAGE_SESSION_COLS = ("session_id", "name", "agent_name", "backend", "cost_usd", "output_tokens", "last_at")


def _usage_summary_text(data: Any) -> str:
    t = data["totals"]
    head = (
        f"{data['start'] or 'all time'} → {data['end']} ({data['tz']}): "
        f"${t['cost_usd']:.2f} list-price equivalent, "
        f"{t['input_tokens'] + t['cache_write_5m_tokens'] + t['cache_write_1h_tokens'] + t['cache_read_tokens']:,} in, "
        f"{t['output_tokens']:,} out"
    )
    groups = [{**g, "cost_usd": f"{g['cost_usd']:.2f}"} for g in data["groups"]]
    buckets = [
        {"start": b["start"][:16], "cost_usd": f"{b['cost_usd']:.2f}", "output_tokens": b["output_tokens"]}
        for b in data["buckets"]
    ]
    return "\n\n".join([
        head,
        f"by {data['by']}:\n" + table(groups, USAGE_GROUP_COLS),
        f"per {data['per']}:\n" + table(buckets, ("start", "cost_usd", "output_tokens")),
        data["basis"],
    ])


def cmd_usage_summary(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {
        "since": args.since,
        "from": args.from_,
        "to": args.to,
        "by": args.by,
        "per": args.per,
        "tz": args.tz,
        "week_start": args.week_start,
        "week_hour": args.week_hour,
    }
    out.emit(c.get("/api/v1/usage/summary", **params), _usage_summary_text)
    return EXIT_OK


def cmd_usage_sessions(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"since": args.since, "from": args.from_, "to": args.to, "limit": args.limit}
    rows = c.get("/api/v1/usage/sessions", **params)
    out.emit(rows, lambda data: table([{**r, "cost_usd": f"{r['cost_usd']:.2f}"} for r in data], USAGE_SESSION_COLS))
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
        "notify": args.notify or None,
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
    if args.notify is not None:
        body["notify"] = args.notify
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


DELEGATION_COLS = ("delegation_id", "target_agent_name", "state", "created_at", "finished_at", "request")
ARTIFACT_COLS = ("id", "title", "kind", "path", "version", "exists", "updated_at")
APP_COLS = ("id", "name", "status", "description")
CHANNEL_COLS = ("id", "name", "app", "state", "agents", "last_message_at")
APP_TOOL_COLS = ("name", "qualified", "description")


def cmd_agents_ask(args: argparse.Namespace, c: Client, out: Out) -> int:
    body = {
        "agent": args.agent,
        "request": args.request,
        "files": args.file or None,
        "session": args.session,
    }
    out.emit(c.call("POST", "/api/v1/delegations", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def _text_arg(text: str | None, path: str | None, what: str) -> str | None:
    """A long text given inline or from a file; not both."""
    if text is not None and path is not None:
        raise ApiError(0, f"Give the {what} inline or with a file, not both.")
    if path is None:
        return text
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise ApiError(0, f"Cannot read {path}: {e.strerror or e}") from None


def cmd_agents_create(args: argparse.Namespace, c: Client, out: Out) -> int:
    body = {
        "name": args.name,
        "description": args.description,
        "instructions": _text_arg(args.instructions, args.instructions_file, "instructions"),
        "avatar": args.avatar,
        "backend": args.engine,
        "model": args.model,
        "capabilities": args.capability,
    }
    out.emit(c.call("POST", "/api/v1/agents", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def cmd_apps_create(args: argparse.Namespace, c: Client, out: Out) -> int:
    if (args.source is None) == (args.brief is None and args.brief_file is None):
        raise ApiError(0, "Give --from <dir> (an app you wrote) or --brief (what to build), one of them.")
    body = {
        "name": args.name,
        "description": args.description,
        "icon": args.icon,
        "from": args.source,
        "brief": _text_arg(args.brief, args.brief_file, "brief"),
        "session": args.session,
    }
    out.emit(c.call("POST", "/api/v1/apps", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def cmd_apps_update(args: argparse.Namespace, c: Client, out: Out) -> int:
    body: dict[str, Any] = {
        k: v for k, v in {"from": args.source, "name": args.name, "description": args.description,
                          "icon": args.icon, "session": args.session}.items() if v is not None
    }
    if args.no_icon:
        body["icon"] = None          # explicit null: clear the emoji
    if not set(body) - {"session"}:
        raise ApiError(0, "Nothing to change: give --from <dir>, --name, --description, --icon or --no-icon.")
    out.emit(c.call("PATCH", f"/api/v1/apps/{_q(args.app)}", body=body))
    return EXIT_OK


def cmd_apps_exec(args: argparse.Namespace, c: Client, out: Out) -> int:
    words = list(args.command)
    # `--data` / `--timeout N` may also come after the app's name, before `--`
    # (argparse's REMAINDER takes everything after the first positional).
    while words and words[0] != "--":
        if words[0] == "--data":
            args.data = True
            words = words[1:]
        elif words[0] == "--timeout" and len(words) > 1:
            try:
                args.timeout = float(words[1])
            except ValueError:
                raise ApiError(0, f"--timeout takes seconds, not {words[1]!r}") from None
            words = words[2:]
        else:
            break
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        raise ApiError(0, "Give the command after --, e.g. octox apps exec Shape -- ./tools/refresh.sh")
    command = words[0] if len(words) == 1 else shlex.join(words)
    body = {"command": command, "where": "data" if args.data else "code", "timeout": args.timeout}
    answer = c.call("POST", f"/api/v1/apps/{_q(args.app)}/exec", body=body, timeout=args.timeout + 30)
    out.emit(answer, lambda d: d["output"] + ("" if d["output"].endswith("\n") or not d["output"] else "\n") + f"[{d['note']}]")
    return EXIT_OK if answer.get("exit_code") == 0 else EXIT_SERVER


def cmd_apps_restart(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.call("POST", f"/api/v1/apps/{_q(args.app)}/restart", timeout=90))
    return EXIT_OK


def cmd_apps_logs(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(
        c.get(f"/api/v1/apps/{_q(args.app)}/logs", lines=args.lines),
        lambda d: "\n".join(d["lines"]) + f"\n[{d['note']}]",
    )
    return EXIT_OK


def cmd_channels_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"limit": args.limit, "cursor": args.cursor}

    def named(page: dict[str, Any]) -> str:
        rows = [
            {
                **ch,
                "agents": ", ".join(a["name"] for a in ch["agents"]),
            }
            for ch in page["items"]
        ]
        return paged(CHANNEL_COLS)({**page, "items": rows})

    out.emit(c.pages("/api/v1/channels", params, args.all), named)
    return EXIT_OK


def cmd_delegations_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {"session": args.session, "limit": args.limit, "cursor": args.cursor}
    out.emit(c.pages("/api/v1/delegations", params, args.all), paged(DELEGATION_COLS))
    return EXIT_OK


def cmd_delegations_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/delegations/{_q(args.delegation)}"))
    return EXIT_OK


def cmd_delegations_follow_up(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(
        c.call(
            "POST",
            f"/api/v1/delegations/{_q(args.delegation)}/follow-up",
            body={"request": args.request},
        )
    )
    return EXIT_OK


def cmd_delegations_cancel(args: argparse.Namespace, c: Client, out: Out) -> int:
    body = {"reason": args.reason} if args.reason else {}
    out.emit(c.call("POST", f"/api/v1/delegations/{_q(args.delegation)}/cancel", body=body))
    return EXIT_OK


def cmd_delegations_answer(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(
        c.call(
            "POST",
            f"/api/v1/delegations/{_q(args.delegation)}/answer",
            body={"choice": args.choice},
        )
    )
    return EXIT_OK


class _Question(argparse.Action):
    """`octox ask` builds its questions in command-line order: the first is the
    positional, each `--question` starts another, and `--option`, `--header`
    and `--multi` belong to the question before them (the first, until a
    `--question`)."""

    def __call__(self, parser, namespace, values, option_string=None):  # type: ignore[override]
        qs: list[dict[str, Any]] = getattr(namespace, "questions", None) or [{"options": []}]
        if self.dest == "first":
            qs[0]["question"] = values
        elif self.dest == "question":
            qs.append({"question": values, "options": []})
        elif self.dest == "option":
            label, _, description = str(values).partition(":")
            qs[-1]["options"].append({"label": label.strip(), "description": description.strip()})
        elif self.dest == "header":
            qs[-1]["header"] = values
        elif self.dest == "multi":
            qs[-1]["multiSelect"] = True
        namespace.questions = qs


def cmd_ask(args: argparse.Namespace, c: Client, out: Out) -> int:
    questions = getattr(args, "questions", None) or []
    if len(questions) > 4:
        raise ApiError(0, "At most 4 questions at once.")
    for i, q in enumerate(questions, start=1):
        if not (2 <= len(q["options"]) <= 4):
            raise ApiError(
                0,
                f"Question {i} needs 2 to 4 --option \"<label>: <description>\" "
                "(the form adds an \"Other\" with free text itself).",
            )
    body = {"questions": questions, "session": args.session}
    out.emit(c.call("POST", "/api/v1/questions", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def cmd_notify(args: argparse.Namespace, c: Client, out: Out) -> int:
    body = {"title": args.title, "body": args.body, "quiet": args.quiet or None, "session": args.session}
    out.emit(c.call("POST", "/api/v1/notifications", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def cmd_artifacts_publish(args: argparse.Namespace, c: Client, out: Out) -> int:
    body = {"path": args.path, "title": args.title, "session": args.session}
    out.emit(c.call("POST", "/api/v1/artifacts", body={k: v for k, v in body.items() if v is not None}))
    return EXIT_OK


def cmd_artifacts_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    params = {
        "session": args.session,
        "everywhere": args.everywhere or None,
        "kind": args.kind,
        "q": args.q,
        "limit": args.limit,
        "cursor": args.cursor,
    }
    out.emit(c.pages("/api/v1/artifacts", params, args.all), paged(ARTIFACT_COLS))
    return EXIT_OK


def cmd_artifacts_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/artifacts/{_q(args.artifact)}"))
    return EXIT_OK


SKILL_COLS = ("name", "on", "origin", "version", "description")
_SKILL_MAX_FILES = 64


def _skill_files(directory: str) -> dict[str, Any]:
    """A skill's files out of a local directory, as `/api/v1/skills` takes them:
    text as text, anything else as base64. Hidden files and folders are left
    out (an editor's, a repo's)."""
    import base64
    import os

    root = os.path.abspath(directory)
    if not os.path.isfile(os.path.join(root, "SKILL.md")):
        raise ApiError(0, f"{directory} has no SKILL.md at its top")
    files: dict[str, Any] = {}
    for here, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith("."):
                continue
            path = os.path.join(here, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            with open(path, "rb") as f:
                data = f.read()
            try:
                files[rel] = data.decode("utf-8")
            except UnicodeDecodeError:
                files[rel] = {"base64": base64.b64encode(data).decode()}
            if len(files) > _SKILL_MAX_FILES:
                raise ApiError(0, f"a skill has at most {_SKILL_MAX_FILES} files")
    return files


def cmd_skills_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get("/api/v1/skills", agent=args.agent), lambda rows: table(rows, SKILL_COLS))
    return EXIT_OK


def cmd_skills_show(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/skills/{_q(args.name)}", agent=args.agent))
    return EXIT_OK


def cmd_skills_write(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.call("POST", "/api/v1/skills", body={"files": _skill_files(args.dir)}))
    return EXIT_OK


def cmd_skills_propose(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.call("POST", "/api/v1/skills/proposals", body={"files": _skill_files(args.dir)}))
    return EXIT_OK


def _first_line(text: str | None, cap: int) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0][:cap] if lines else ""


def _render_apps(apps: Any) -> str:
    blocks = []
    for a in apps:
        lines = [f"{a['name']} [{a['id']}] — {a['status']}"]
        if a.get("description"):
            lines.append(f"  {_first_line(a['description'], 200)}")
        for link in a.get("links") or []:
            lines.append(f"  page: {link['target']}" + (f" — {link['describe']}" if link.get("describe") else ""))
        for t in a.get("tools") or []:
            lines.append(f"  tool: {t['name']} — {_first_line(t.get('description'), 160)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) or "(no apps)"


def cmd_apps_list(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get("/api/v1/apps"), _render_apps)
    return EXIT_OK


def cmd_apps_tools(args: argparse.Namespace, c: Client, out: Out) -> int:
    out.emit(c.get(f"/api/v1/apps/{_q(args.app)}/tools"), lambda d: table(d, APP_TOOL_COLS))
    return EXIT_OK


def cmd_apps_open(args: argparse.Namespace, c: Client, out: Out) -> int:
    body = {"target": args.target or "", "title": args.title}
    out.emit(
        c.call(
            "POST",
            f"/api/v1/apps/{_q(args.app)}/open",
            body={k: v for k, v in body.items() if v is not None},
        )
    )
    return EXIT_OK


def cmd_apps_call(args: argparse.Namespace, c: Client, out: Out) -> int:
    try:
        arguments = json.loads(args.json) if args.json else {}
    except ValueError as e:
        raise ApiError(0, f"--json is not JSON: {e}") from None
    if not isinstance(arguments, dict):
        raise ApiError(0, "--json must be an object: the tool's arguments by name.")
    body: dict[str, Any] = {"arguments": arguments}
    if args.session:
        body["session"] = args.session
    out.emit(
        c.call(
            "POST",
            f"/api/v1/apps/{_q(args.app)}/tools/{_q(args.tool)}",
            body=body,
            timeout=APP_TOOL_TIMEOUT_SECONDS,
        ),
        lambda d: d.get("text") or "",
    )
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
octox — the Octopus command line: one way in to Octopus's data, for every agent, Application and person.

Inside an Octopus session it is already signed in as that session
(OCTO_TOKEN, OCTO_API_BASE). Elsewhere: `octox login --base URL`.

Output is JSON unless --human. Exit codes: 0 ok, 1 server error, 2 usage,
3 not found, 4 not allowed, 5 server unreachable.

Ask a noun for its verbs: `octox sessions --help`."""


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
    p.add_argument("--tz", help="Time zone for --cron / --at, e.g. America/Los_Angeles (default: the person's own, as their browser reports it)")


# --------------------------------------------------- the person's own routes

API_METHODS = ("get", "post", "put", "patch", "delete")


def _multipart(fields: list[str]) -> tuple[bytes, str]:
    """`name=path` pairs as one multipart/form-data body (stdlib only)."""
    boundary = f"octox-{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for field in fields:
        name, sep, path = field.partition("=")
        if not sep or not name or not path:
            raise ApiError(0, f"--file takes name=path, not {field!r}")
        try:
            with open(os.path.expanduser(path), "rb") as fh:
                content = fh.read()
        except OSError as e:
            raise ApiError(0, f"--file {name}: {e.strerror or e}") from None
        filename = os.path.basename(path).replace('"', "")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode()
            + content
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def cmd_api_routes(args: argparse.Namespace, c: Client, out: Out) -> int:
    answer = c.get("/api/v1/routes")
    if args.grep:
        needle = args.grep.lower()
        answer["routes"] = [
            r
            for r in answer["routes"]
            if needle in r["path"].lower()
            or needle in r["does"].lower()
            or any(needle in f.lower() for f in r.get("body") or [])
        ]
    out.emit(answer, lambda d: table(d["routes"], ("method", "path", "does", "body"), width=80))
    return EXIT_OK


def cmd_api(args: argparse.Namespace, c: Client, out: Out) -> int:
    path = args.path
    if not path.startswith("/api/") or path.startswith("/api/v1/"):
        raise ApiError(0, "a person's route is a path under /api/ (not /api/v1/: those are octox's own commands)")
    if sum(1 for x in (args.json, args.json_file, args.file) if x) > 1:
        raise ApiError(0, "give one body: --json, --json-file or --file")
    body = None
    raw = None
    if args.json is not None:
        try:
            body = json.loads(args.json)
        except ValueError as e:
            raise ApiError(0, f"--json is not JSON: {e}") from None
    elif args.json_file:
        try:
            with open(os.path.expanduser(args.json_file), encoding="utf-8") as fh:
                body = json.load(fh)
        except (OSError, ValueError) as e:
            raise ApiError(0, f"--json-file: {e}") from None
    elif args.file:
        raw = _multipart(args.file)
    params = {}
    for pair in args.query or []:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise ApiError(0, f"--query takes key=value, not {pair!r}")
        params[key] = value
    answer = c.call(args.verb.upper(), path, params=params, body=body, raw=raw)
    out.emit(answer if answer is not None else {"ok": True})
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--human", action="store_true", default=argparse.SUPPRESS, help="Tables instead of JSON")
    common.add_argument("--base", default=argparse.SUPPRESS, help="Server URL (default: OCTO_API_BASE)")

    root = argparse.ArgumentParser(
        prog="octox",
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
    p = leaf(nouns, "login", cmd_login, "Sign in and save the token in ~/.config/octox/config.json")
    p.add_argument("--username")
    p.add_argument("--token", action="store_true", help="Paste a token instead (read from a prompt or stdin)")
    leaf(nouns, "logout", cmd_logout, "Revoke the saved token and forget it")

    v = noun("agents", "The account's agents")
    p = leaf(v, "list", cmd_agents_list, "List agents, newest first")
    p.add_argument("--archived", action="store_true", help="Include archived agents")
    _paging(p)
    p = leaf(v, "show", cmd_agents_show, "One agent in full")
    p.add_argument("agent", help="An id or an exact name")
    p = leaf(
        v,
        "ask",
        cmd_agents_ask,
        "Delegate to another agent. Returns at once; the reply arrives as a new turn "
        "starting [agent-reply:<agent> delegation=<id>]",
    )
    p.add_argument("agent", help="The agent's exact name")
    p.add_argument("request", help="Self-contained: the other agent never sees this conversation")
    p.add_argument("--file", action="append", help="A file in this session's working directory (repeatable)")
    p.add_argument("--session", help="The asking session (inside a session: its own, the default)")
    p = leaf(
        v,
        "create",
        cmd_agents_create,
        "Make a new Agent in the user's account, which may do no more than you. "
        "The user sees it as a card and can undo it",
    )
    p.add_argument("name", help="Its name, unique among the account's Agents")
    p.add_argument("--description", help="What it is for: how other Agents and the user choose it")
    p.add_argument("--instructions", help="What it is told before every conversation")
    p.add_argument("--instructions-file", help="The instructions, from a file")
    p.add_argument("--avatar", help="An emoji")
    p.add_argument("--engine", choices=["claude-code", "codex", "antigravity"], help="Yours by default")
    p.add_argument("--model", help="A model its engine takes; its default otherwise")
    p.add_argument(
        "--capability", action="append",
        help="What it may do through octox (repeatable); by default a new Agent's, within yours",
    )

    v = noun("delegations", "Work this session asked other agents to do (octox agents ask)")
    p = leaf(v, "list", cmd_delegations_list, "A session's delegations, newest first")
    p.add_argument("--session", help="Inside a session: its own, the default")
    _paging(p)
    p = leaf(v, "show", cmd_delegations_show, "One delegation")
    p.add_argument("delegation")
    p = leaf(
        v,
        "follow-up",
        cmd_delegations_follow_up,
        "Continue a delegation in the same child session; they keep the earlier rounds",
    )
    p.add_argument("delegation")
    p.add_argument("request")
    p = leaf(v, "cancel", cmd_delegations_cancel, "Stop a delegation in flight")
    p.add_argument("delegation")
    p.add_argument("--reason")
    p = leaf(
        v,
        "answer",
        cmd_delegations_answer,
        "Answer the question an [agent-question:…] turn brought, with one option's label",
    )
    p.add_argument("delegation")
    p.add_argument("choice")

    p = leaf(
        nouns,
        "ask",
        cmd_ask,
        "Ask the user. Returns at once; end your turn — the answer arrives as a new turn "
        "starting [user-answer question=<id>]",
    )
    p.add_argument("first", metavar="question", action=_Question, help="The (first) question")
    p.add_argument(
        "--option", action=_Question, metavar='"LABEL: DESCRIPTION"',
        help="An answer to offer, 2 to 4 per question (the form adds Other)",
    )
    p.add_argument("--header", action=_Question, help="A short tag shown above the question (≤40)")
    p.add_argument("--multi", action=_Question, nargs=0, help="More than one option may be chosen")
    p.add_argument("--question", action=_Question, help="Another question; up to 4 in all")
    p.add_argument("--session", help="Whose person (inside a session: its own, the default)")

    p = leaf(
        nouns,
        "notify",
        cmd_notify,
        "Tell the user something on their devices (a phone, a browser) — only what they "
        "would want to know now. In a schedule's run, only when its notifications are on",
    )
    p.add_argument("title", help="What they read first (≤120)")
    p.add_argument("--body", help="A sentence or two more (≤400)")
    p.add_argument("--quiet", action="store_true", help="No sound, not held on the screen")
    p.add_argument("--session", help="Whose person (inside a session: its own, the default)")

    v = noun("channels", "What outside apps reach the user's agents (the user decides, in Octopus)")
    p = leaf(v, "list", cmd_channels_list, "Channels: each outside app, its state and the agents it reaches")
    _paging(p)

    v = noun("artifacts", "Files published for the user to look at, kept in their Artifacts app")
    p = leaf(
        v,
        "publish",
        cmd_artifacts_publish,
        "Publish a file from this session's working directory; it shows as a card. "
        "Publishing the same path again keeps a new version",
    )
    p.add_argument("path", help="Relative to the working directory, or absolute inside it")
    p.add_argument("--title", help="What the user sees it called (default: the file's name)")
    p.add_argument("--session", help="Inside a session: its own, the default")
    p = leaf(v, "list", cmd_artifacts_list, "Artifacts, newest first (inside a session: its own)")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--session", help="This conversation's")
    where.add_argument("--everywhere", action="store_true", help="Every conversation's")
    p.add_argument("--kind", help="markdown, code, text, image, pdf, html, table, file")
    p.add_argument("--q", help="Words in the title or path")
    _paging(p)
    p = leaf(v, "show", cmd_artifacts_show, "One artifact")
    p.add_argument("artifact")

    v = noun("skills", "An agent's own skills: instructions for tasks it loads by itself")
    p = leaf(v, "list", cmd_skills_list, "Your skills (or another agent's, by --agent), each on or off")
    p.add_argument("--agent", help="Another agent, by id or exact name: its skills, if you may read its work")
    p = leaf(v, "show", cmd_skills_show, "One skill: its SKILL.md and its files")
    p.add_argument("name")
    p.add_argument("--agent", help="Another agent's, by id or exact name")
    p = leaf(
        v,
        "write",
        cmd_skills_write,
        "Keep a directory with a SKILL.md as a skill of yours: a new one, or a new "
        "version of one of yours an agent wrote. The user sees it as a card",
    )
    p.add_argument("dir", help="The skill's directory, its SKILL.md at the top")
    p = leaf(
        v,
        "propose",
        cmd_skills_propose,
        "Propose a skill, or a change to one of yours the user wrote or brought in; the user decides",
    )
    p.add_argument("dir", help="The skill's directory, its SKILL.md at the top")

    v = noun(
        "api",
        "Act for the user in Octopus: any of their own routes, as they would from the web app "
        "(needs 'Act for you in Octopus'; signing in stays theirs)",
    )
    p = leaf(v, "routes", cmd_api_routes, "What you may do for the user: every route, and what is theirs alone")
    p.add_argument("--grep", help="Only routes whose path, description or body fields have this")
    for method in API_METHODS:
        p = leaf(v, method, cmd_api, f"{method.upper()} one of the user's routes, as the user")
        p.add_argument("path", help="The route's path with its ids filled in, e.g. /api/agents/<id>")
        p.add_argument("--json", help="The body, a JSON value")
        p.add_argument("--json-file", help="The body, from a JSON file")
        p.add_argument("--file", action="append", metavar="NAME=PATH", help="Upload a file as form field NAME (repeatable)")
        p.add_argument("--query", action="append", metavar="KEY=VALUE", help="A query parameter (repeatable)")
    v = noun("apps", "The user's Applications: link to a page in one, run one of its tools, make or change one")
    leaf(v, "list", cmd_apps_list, "Each app, the pages it declares and the tools it offers")
    p = leaf(v, "tools", cmd_apps_tools, "One app's tools, each with its input schema")
    p.add_argument("app", help="An id or the app's name")
    p = leaf(
        v,
        "open",
        cmd_apps_open,
        "Show the user a link card to a page in an app; their click opens it in the side panel",
    )
    p.add_argument("app", help="An id or the app's name")
    p.add_argument("target", nargs="?", default="", help="The page, e.g. '#/note/inbox%%2Ftoday.md'; empty for the front page")
    p.add_argument("--title", help="What the card says (default: the app's name)")
    p = leaf(v, "call", cmd_apps_call, "Run one of an app's tools; the user sees its card")
    p.add_argument("app", help="An id or the app's name")
    p.add_argument("tool", help="The tool's name, from `octox apps tools <app>`")
    p.add_argument("--json", help="The arguments, a JSON object matching the tool's input schema")
    p.add_argument("--session", help="Inside a session: its own, the default")
    p = leaf(
        v,
        "create",
        cmd_apps_create,
        "Make a new application: from a directory you wrote (--from), or built from a "
        "brief as the Applications page builds one (--brief). The user sees it as a card",
    )
    p.add_argument("name", help="Its name, unique among the account's apps")
    p.add_argument("--description", required=True, help="What it is for, in a sentence")
    p.add_argument("--from", dest="source", help="A directory in this session's working directory, index.html at its top")
    p.add_argument("--brief", help="What to build, for an agent to build it in its own session")
    p.add_argument("--brief-file", help="The brief, from a file")
    p.add_argument("--icon", help="An emoji")
    p.add_argument("--session", help="Inside a session: its own, the default")

    p = leaf(
        v,
        "update",
        cmd_apps_update,
        "Change an application you made: its code from a directory you wrote (--from; "
        "its data is kept), its name, description or emoji",
    )
    p.add_argument("app", help="An id or the app's name")
    p.add_argument("--from", dest="source", help="A directory in this session's working directory: the new version, index.html at its top")
    p.add_argument("--name", help="A new name, unique among the account's apps")
    p.add_argument("--description", help="What it is for, in a sentence")
    icon = p.add_mutually_exclusive_group()
    icon.add_argument("--icon", help="An emoji, shown instead of the app's own icon file")
    icon.add_argument("--no-icon", action="store_true", help="Clear the emoji, so the app's own icon file (icon.svg …) shows")
    p.add_argument("--session", help="Inside a session: its own, the default")
    p = leaf(
        v,
        "exec",
        cmd_apps_exec,
        "Run a command inside an app's code directory, or its data directory with --data: "
        "its own scripts, git in its data, reading what it wrote (an app you made, or any "
        "while acting for the user)",
    )
    p.add_argument("app", help="An id or the app's name")
    p.add_argument("--data", action="store_true", help="In its data directory ($APP_DATA_DIR) rather than its code")
    p.add_argument("--timeout", type=float, default=120.0, help="Seconds before it is stopped (at most 600)")
    p.add_argument("command", nargs=argparse.REMAINDER, help="The command, after --")
    p = leaf(v, "restart", cmd_apps_restart, "Restart an app's backend on its current code")
    p.add_argument("app", help="An id or the app's name")
    p = leaf(v, "logs", cmd_apps_logs, "An app's backend output, newest last")
    p.add_argument("app", help="An id or the app's name")
    p.add_argument("--lines", type=int, default=200, help="How many (at most 2000)")

    v = noun("sessions", "Sessions and their transcripts")
    p = leaf(v, "list", cmd_sessions_list, "List sessions, newest first")
    p.add_argument("--agent", help="An agent's id or exact name")
    p.add_argument("--status", choices=["idle", "running", "waiting_approval"])
    p.add_argument("--origin", help="user, schedule, delegation, fork, application, app, channel")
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
        choices=["user", "schedule", "delegation", "fork", "application", "app", "channel"],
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

    v = noun(
        "usage",
        "What the account spent: tokens by engine, Agent and model, with their API "
        "list-price equivalent",
    )
    for name, handler, what in (
        ("summary", cmd_usage_summary, "Totals, the split by engine, Agent or model, and a bucket per day or week"),
        ("sessions", cmd_usage_sessions, "The sessions that spent most"),
    ):
        p = leaf(v, name, handler, what)
        p.add_argument("--since", default="30d", help="How far back: 7d, 30d, 90d, or all (default 30d)")
        p.add_argument("--from", dest="from_", metavar="ISO", help="Start of the range (overrides --since)")
        p.add_argument("--to", metavar="ISO", help="End of the range (default now)")
        if name == "summary":
            p.add_argument("--by", choices=["backend", "agent", "model"], default="backend")
            p.add_argument("--per", choices=["day", "week"], default="week")
            p.add_argument("--tz", default="UTC", help="IANA time zone, e.g. America/Los_Angeles")
            p.add_argument(
                "--week-start", choices=["mon", "tue", "wed", "thu", "fri", "sat", "sun"], default="mon",
                help="The weekday a week starts on (a plan's reset)",
            )
            p.add_argument("--week-hour", type=int, default=0, help="The hour a week starts at (0-23)")
        else:
            p.add_argument("--limit", type=int, default=20, help="At most this many (max 200)")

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
    where.add_argument(
        "--in-session",
        dest="in_session",
        action="store_const",
        const=True,
        help="Fires land in this session (the default inside a session)",
    )
    where.add_argument(
        "--new-session-each-fire",
        dest="in_session",
        action="store_const",
        const=False,
        help="Each fire gets a fresh session (the default outside one)",
    )
    where.add_argument("--session", help="Fires land in this session of the agent's")
    p.add_argument(
        "--notify",
        action="store_true",
        help="A fire may tell the user on their devices (octox notify): for a reminder, "
        "or a watch whose point is to say when something happens",
    )
    p = leaf(v, "update", cmd_schedule_update, "Change a schedule; a new recurrence replaces the old one")
    p.add_argument("schedule")
    p.add_argument("--prompt")
    p.add_argument("--name")
    _schedule_recurrence(p)
    on_off = p.add_mutually_exclusive_group()
    on_off.add_argument("--enable", action="store_true")
    on_off.add_argument("--disable", action="store_true")
    told = p.add_mutually_exclusive_group()
    told.add_argument(
        "--notify", dest="notify", action="store_const", const=True,
        help="A fire may tell the user on their devices",
    )
    told.add_argument(
        "--no-notify", dest="notify", action="store_const", const=False,
        help="A fire never tells the user; its result waits to be read",
    )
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


# `octox bg run`'s own options; every other word after `run` is the command's.
_BG_RUN_OPTIONS = ("--description", "--session")


def prepare_argv(argv: Sequence[str]) -> list[str]:
    """`argv` as the parser should read it.

    `octox bg run pytest -q tests/ --description suite` means the command
    `pytest -q tests/`: a command's own options are the command's, not `octox`'s,
    and asking for quotes around it only turns a natural call into a usage
    error. So for `bg run`, `--description` and `--session` (with their values)
    are lifted out wherever they stand and the rest, in order, is the command,
    after a `--`. An explicit `--`, or help asked for first, is left alone.
    """
    argv = list(argv)
    i = 0
    while i < len(argv) and argv[i].startswith("-"):  # `octox`'s own: --human, --base X
        i += 1 if argv[i] == "--human" or "=" in argv[i] else 2
    if argv[i : i + 2] != ["bg", "run"]:
        return argv
    head, rest = argv[: i + 2], argv[i + 2 :]
    if "--" in rest or (rest and rest[0] in ("-h", "--help")):
        return argv
    own: list[str] = []
    command: list[str] = []
    j = 0
    while j < len(rest):
        word = rest[j]
        if word in _BG_RUN_OPTIONS and j + 1 < len(rest):
            own += [word, rest[j + 1]]
            j += 2
            continue
        if word.startswith(tuple(f"{o}=" for o in _BG_RUN_OPTIONS)):
            own.append(word)
        else:
            command.append(word)
        j += 1
    return head + own + (["--", *command] if command else [])


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    return build_parser().parse_args(prepare_argv(argv))


def main(argv: Sequence[str] | None = None, transport: Transport = urllib_transport) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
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
        print(f"octox: {message}", file=sys.stderr)
    else:
        print(json.dumps({"error": {"status": status, "message": message}}), file=sys.stderr)
