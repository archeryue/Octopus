"""An application's pages: its `octopus.json`, and what a link into it may be
(docs/plans/apps-in-the-conversation.md §4).

A link is `{app, target}`, opened at `/apps/{app}/{target}` — the URL the app
is already served at — so every app that exists is linkable at its front page
with no change at all. An app that wants deep links says which pages it has in
a manifest at its root:

    {"links": [{"target": "#/note/{path}", "describe": "A note, by vault path"}],
     "navigate": "hash"}

`links` is read by the agent (`mcp__apps__list`), not enforced by Octopus;
`navigate` tells the side panel how to move an app that is already open.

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

from .applications import AppFileSource, is_safe_relative_path, resolve_within
from .models import AppLinkTemplate, AppManifest
from .runtime import TenantId, get_runtime

logger = logging.getLogger(__name__)

MANIFEST_NAME = "octopus.json"

# A manifest is a few hundred bytes; anything this large is not one, and is
# not read into memory on every list call.
MAX_MANIFEST_BYTES = 64 * 1024

# Prefixes the app's own server owns (`/apps/{id}/api/*` is its backend,
# `agent/*` its conversations with an agent — app-agent-access.md). Neither is
# a page a person can be shown.
RESERVED_PREFIXES = ("api/", "agent/")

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
        if path.startswith(RESERVED_PREFIXES) or path in ("api", "agent"):
            raise InvalidTarget(
                "api/ and agent/ are the app's own server, not pages; link to a page"
            )
    return t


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
    navigate = raw.get("navigate")
    return AppManifest(links=links, navigate=navigate if navigate in ("hash", "message") else None)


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
