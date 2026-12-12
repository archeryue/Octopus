"""An application's pages: its `octopus.json`, and what a link into it may be
(docs/plans/apps-in-the-conversation.md §4).

A link is `{app, target}`, opened at `/apps/{app}/{target}` — the URL the app
is already served at — so every app that exists is linkable at its front page
with no change at all. An app that wants deep links says which pages it has in
a manifest at its root:

    {"links": [{"target": "#/note/{path}", "describe": "A note, by vault path"}],
     "navigate": "hash"}

`links` is read by the agent (`octox apps list`), not enforced by Octopus;
`navigate` tells the side panel how to move an app that is already open;
`tools` are what the agent can call on the app's backend
(docs/plans/app-tools-and-cards.md §3).

Read live, through the owner's runtime like every other file of an app's, and
never cached on the row: a manifest an agent edits in the build session — or a
user edits by hand — is the manifest the next call sees. A missing or broken
manifest is the empty one, never an error: it is an app's optional
self-description, and a typo in it must not make the app unopenable.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import unquote

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .applications import AppFileSource, is_safe_relative_path, resolve_within
from .models import AppLinkTemplate, AppManifest, AppToolSpec, AppToolView
from .runtime import TenantId, get_runtime

logger = logging.getLogger(__name__)

MANIFEST_NAME = "octopus.json"

# A manifest is a few hundred bytes; anything this large is not one, and is
# not read into memory on every list call.
MAX_MANIFEST_BYTES = 64 * 1024

# Prefixes the app's own server owns (`/apps/{id}/api/*` is its backend,
# `agent/*` its conversations with an agent — app-agent-access.md, `octopus/*`
# what Octopus serves the app, its cards — app-tools-and-cards.md §7). None is
# a page a person can be shown.
RESERVED_PREFIXES = ("api/", "agent/", "octopus/")
_RESERVED_NAMES = ("api", "agent", "octopus")

# A tool (app-tools-and-cards.md §3): a name the model can type, a description
# it reads, and a schema small enough to sit in every turn's tool list.
TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
MAX_TOOLS = 8
MAX_TOOL_DESCRIPTION = 1024
MAX_TOOL_SCHEMA_BYTES = 8 * 1024

# A link's target is shown in the conversation and becomes an iframe URL; a
# control character in it is never intended and could disguise what it opens.
_FORBIDDEN_CHARS = frozenset(chr(c) for c in range(0x20)) | {"\x7f", "\\"}
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class InvalidTarget(ValueError):
    """A target that is not a page inside the app. The message says what to
    pass instead — it goes back to the model verbatim."""


def normalize_target(target: str) -> str:
    """`target` as a link may carry it, or `InvalidTarget`.

    App-relative only: a fragment (`#/note/x`), a query (`?q=x`), or a relative
    path (`notes/x.html#top`) that stays inside the app's directory. Never
    absolute, never another origin, never a reserved prefix.
    """
    t = (target or "").strip()
    if not t:
        return ""
    if any(ch in _FORBIDDEN_CHARS for ch in t):
        raise InvalidTarget("target contains control characters or a backslash")
    path = t
    for sep in ("#", "?"):
        path = path.split(sep, 1)[0]
    # Any scheme at all — `https:`, `javascript:`, `mailto:`, and `http:x`,
    # which a browser resolves against the page as if it were relative.
    if t.startswith("/") or _SCHEME.match(path):
        raise InvalidTarget(
            "target must be relative to the app — e.g. '#/note/inbox.md', '?q=x' or "
            "'page.html' — not an absolute path or another site"
        )
    if path:
        # Checked as the browser will read it: the URL parser treats `%2e%2e`
        # as `..`, so the literal string is not the path that gets opened.
        path = unquote(path)
        if not is_safe_relative_path(path):
            raise InvalidTarget("target's path must stay inside the app (no '..')")
        if path.startswith(RESERVED_PREFIXES) or path in _RESERVED_NAMES:
            raise InvalidTarget(
                "api/, agent/ and octopus/ are servers, not pages; link to a page"
            )
    return t


def normalize_endpoint(endpoint: str) -> str:
    """A tool's `endpoint`, or `InvalidTarget`: a path under the app's `api/`
    (its own backend — `/apps/{id}/api/*`), with no query or fragment, that
    stays inside it. A tool is never a page and never another server."""
    e = (endpoint or "").strip()
    if not e:
        raise InvalidTarget("a tool needs an endpoint under api/")
    if any(ch in _FORBIDDEN_CHARS for ch in e) or "?" in e or "#" in e:
        raise InvalidTarget("an endpoint is a plain path, without a query or fragment")
    if e.startswith("/") or _SCHEME.match(e):
        raise InvalidTarget("an endpoint is relative to the app, e.g. 'api/tools/search'")
    path = unquote(e)
    if not path.startswith("api/") or path == "api/" or not is_safe_relative_path(path):
        raise InvalidTarget("an endpoint must be a path under api/ (the app's backend)")
    return e


def parse_tool(entry: Any) -> AppToolSpec:
    """One `tools` entry, or `ValueError` saying what is wrong with it."""
    if not isinstance(entry, dict):
        raise ValueError("not an object")
    name = entry.get("name")
    if not isinstance(name, str) or not TOOL_NAME.match(name):
        raise ValueError(f"name {name!r} is not [a-z][a-z0-9_]{{0,31}}")
    description = entry.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("needs a description")
    if len(description) > MAX_TOOL_DESCRIPTION:
        raise ValueError(f"description is over {MAX_TOOL_DESCRIPTION} characters")
    schema = entry.get("input_schema", {"type": "object", "properties": {}})
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError('input_schema must be a JSON Schema with "type": "object"')
    if len(json.dumps(schema)) > MAX_TOOL_SCHEMA_BYTES:
        raise ValueError(f"input_schema is over {MAX_TOOL_SCHEMA_BYTES} bytes")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise ValueError(f"input_schema is not a valid JSON Schema: {e.message}") from None
    endpoint = entry.get("endpoint")
    if not isinstance(endpoint, str):
        raise ValueError("needs an endpoint under api/")
    try:
        endpoint = normalize_endpoint(endpoint)
    except InvalidTarget as e:
        raise ValueError(str(e)) from None
    return AppToolSpec(
        name=name,
        description=description.strip(),
        input_schema=schema,
        endpoint=endpoint,
        view=parse_view(entry.get("view")),
    )


def parse_view(raw: Any) -> AppToolView | None:
    """A tool's `view` (plugins.md §3): `{"page": "plugins/pick.html"}`, a page
    of the app's own, optionally with the `csp` an MCP App declares."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("view must be an object with a page")
    page = raw.get("page")
    if not isinstance(page, str):
        raise ValueError("view needs a page, a file of the app's own")
    try:
        page = normalize_target(page)
    except InvalidTarget as e:
        raise ValueError(f"view page: {e}") from None
    if not page.lower().endswith((".html", ".htm")) or "?" in page or "#" in page:
        raise ValueError("view page must be an .html file of the app's own")
    csp = raw.get("csp")
    if csp is not None and not isinstance(csp, dict):
        raise ValueError("view csp must be an object, as an MCP App declares it")
    return AppToolView(page=page, csp=csp)


def parse_manifest(raw: Any, *, where: str = "") -> AppManifest:
    """The manifest in `raw` (decoded JSON), keeping every part that is valid.

    Lenient on purpose: an entry that is malformed is dropped, not the whole
    file, so one bad link does not hide the good ones from the agent.
    """
    if not isinstance(raw, dict):
        logger.info("ignoring %s %s: not a JSON object", MANIFEST_NAME, where)
        return AppManifest()
    links: list[AppLinkTemplate] = []
    for entry in raw.get("links") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("target"), str):
            continue
        try:
            target = normalize_target(entry["target"])
        except InvalidTarget as e:
            logger.info("ignoring link %r in %s %s: %s", entry["target"], MANIFEST_NAME, where, e)
            continue
        describe = entry.get("describe")
        links.append(
            AppLinkTemplate(target=target, describe=describe if isinstance(describe, str) else "")
        )
    tools: list[AppToolSpec] = []
    for entry in raw.get("tools") or []:
        try:
            tool = parse_tool(entry)
        except ValueError as e:
            label = entry.get("name") if isinstance(entry, dict) else entry
            logger.info("ignoring tool %r in %s %s: %s", label, MANIFEST_NAME, where, e)
            continue
        if any(t.name == tool.name for t in tools):
            logger.info("ignoring a second tool named %r in %s %s", tool.name, MANIFEST_NAME, where)
            continue
        if len(tools) == MAX_TOOLS:
            logger.info("ignoring tools past the first %d in %s %s", MAX_TOOLS, MANIFEST_NAME, where)
            break
        tools.append(tool)
    navigate = raw.get("navigate")
    return AppManifest(
        links=links,
        navigate=navigate if navigate in ("hash", "message") else None,
        tools=tools,
    )


async def read_manifest(
    tenant: TenantId, app_dir: str, *, files: AppFileSource | None = None
) -> AppManifest:
    """The app's `octopus.json`, or the empty manifest when it has none (or
    one that cannot be read as one). `files` is where the app's files are read
    from — the owner's runtime unless the app is bundled (`app_files`)."""
    path = await resolve_within(tenant, app_dir, MANIFEST_NAME, files=files)
    if path is None:
        return AppManifest()
    rt = files if files is not None else get_runtime()
    st = await rt.stat(tenant, path)
    if st is None or st.kind != "file":
        return AppManifest()
    if st.size > MAX_MANIFEST_BYTES:
        logger.info("ignoring %s in %s: %d bytes", MANIFEST_NAME, app_dir, st.size)
        return AppManifest()
    try:
        raw = json.loads((await rt.read_file(tenant, path)).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.info("ignoring %s in %s: %s", MANIFEST_NAME, app_dir, e)
        return AppManifest()
    return parse_manifest(raw, where=f"in {app_dir}")
