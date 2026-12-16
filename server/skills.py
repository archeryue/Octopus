"""Skills: what an Agent knows how to do, in its person's hands (docs/plans/skills.md).

A skill belongs to one Agent and is managed in that Agent's config (Archer,
2026-12-13): there is no account library. A skill is a directory with a
`SKILL.md` (front matter `name` and `description`, then instructions) and any
files it names. Every change is a version, kept whole in the account's runtime
at `<skills>/<skill id>/v<n>/`; the newest is what the Agent gets, unless its
person turned the skill off.

Before a turn, the Agent's enabled skills are laid out in one directory of its
own (`<agent state>/skills/`, shaped as a Claude Code plugin), rewritten only
when what it holds changed; each engine is pointed at it the way §5 found it
takes one (`RuntimeProfile.skills`). Nothing goes into a sign-in's shared home
or the person's working directory, so one Agent's skill never reaches another.

An Agent with the `skills` capability writes its own skills through `octox
skills`, and may change only those an Agent wrote; one its person wrote or
brought in it proposes, and its person decides.

Besides its own, every Agent is given the skills Octopus ships
(`bundled_skills`, docs/plans/platform-skills.md): read only, on unless its
person switched one off for it, given only where its runtime has what the
skill needs, and standing aside for an own skill of the same name.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import posixpath
import re
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx2
import yaml

from .agent_memory import agent_state_dir
from .runtime import get_runtime
from .scoping import UNSCOPED
from .workspace import paths_for

logger = logging.getLogger(__name__)

SKILL_FILE = "SKILL.md"
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_DESCRIPTION = 1024
MAX_FILES = 64
MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
# A file a person should read in full before a skill from outside is added:
# it runs, with the Agent's access.
SCRIPT = re.compile(r"\.(sh|bash|zsh|py|js|mjs|cjs|ts|rb|pl|php|ps1|bat|cmd|exe|bin)$", re.I)
DRAFT_SECONDS = 30 * 60
IMPORT_TIMEOUT = 20.0
STAMP = ".octopus-skills.json"
PLUGIN_NAME = "octopus-agent-skills"


class SkillError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ------------------------------------------------------------------ the files


@dataclass(frozen=True)
class Parsed:
    name: str
    description: str


def front_matter(text: str) -> Parsed:
    """`name` and `description` from a SKILL.md's YAML front matter, or the
    `SkillError` that says what is missing."""
    if not text.startswith("---"):
        raise SkillError("SKILL.md starts with front matter: ---, name:, description:, ---")
    end = text.find("\n---", 3)
    if end < 0:
        raise SkillError("SKILL.md's front matter is not closed with ---")
    try:
        meta = yaml.safe_load(text[3:end]) or {}
    except yaml.YAMLError as e:
        raise SkillError(f"SKILL.md's front matter is not YAML: {e}") from None
    if not isinstance(meta, dict):
        raise SkillError("SKILL.md's front matter is not a mapping")
    name = str(meta.get("name") or "").strip()
    description = " ".join(str(meta.get("description") or "").split())
    if not NAME.match(name):
        raise SkillError(f"a skill's name is lowercase letters, digits and -, up to 64: {name!r}")
    if not description:
        raise SkillError("a skill needs a description: it is how its Agent knows when to use it")
    if len(description) > MAX_DESCRIPTION:
        raise SkillError(f"a skill's description is at most {MAX_DESCRIPTION} characters")
    return Parsed(name=name, description=description)


def clean_path(path: str) -> str:
    """A file's path inside a skill: relative, normalized, never out of it."""
    p = path.replace("\\", "/").strip()
    if not p or p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        raise SkillError(f"{path!r} is not a path inside the skill")
    norm = posixpath.normpath(p)
    if norm in (".", "") or norm.startswith("../") or norm == ".." or "/../" in f"/{norm}/":
        raise SkillError(f"{path!r} leaves the skill")
    if any(part in ("", ".", "..") for part in norm.split("/")):
        raise SkillError(f"{path!r} is not a path inside the skill")
    return norm


def check(files: dict[str, bytes]) -> tuple[Parsed, dict[str, bytes]]:
    """A skill's files, checked: a SKILL.md with front matter, every path
    inside it, and within the limits. Returns its front matter and the files
    under their clean paths, SKILL.md first."""
    clean: dict[str, bytes] = {}
    for path, data in files.items():
        p = clean_path(path)
        if p in clean:
            raise SkillError(f"{p} is given twice")
        if len(data) > MAX_FILE_BYTES:
            raise SkillError(f"{p} is over {MAX_FILE_BYTES // 1024} KB")
        clean[p] = data
    if SKILL_FILE not in clean:
        raise SkillError("a skill has a SKILL.md at its top")
    if len(clean) > MAX_FILES:
        raise SkillError(f"a skill has at most {MAX_FILES} files")
    if sum(len(d) for d in clean.values()) > MAX_TOTAL_BYTES:
        raise SkillError(f"a skill is at most {MAX_TOTAL_BYTES // (1024 * 1024)} MB in all")
    try:
        text = clean[SKILL_FILE].decode("utf-8")
    except UnicodeDecodeError:
        raise SkillError("SKILL.md is not UTF-8 text") from None
    parsed = front_matter(text)
    ordered = {SKILL_FILE: clean.pop(SKILL_FILE), **dict(sorted(clean.items()))}
    return parsed, ordered


def manifest(files: dict[str, bytes]) -> list[dict[str, Any]]:
    return [{"path": p, "size": len(d)} for p, d in files.items()]


def is_script(path: str) -> bool:
    return bool(SCRIPT.search(path))


def text_or_none(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# ------------------------------------------------------------------ import


async def _fetch(client: httpx2.AsyncClient, url: str) -> bytes:
    r = await client.get(url, follow_redirects=True)
    if r.status_code != 200:
        raise SkillError(f"{url} answered {r.status_code}", 502)
    if len(r.content) > MAX_TOTAL_BYTES:
        raise SkillError(f"{url} is too large for a skill", 413)
    return r.content


_GITHUB_TREE = re.compile(r"^/([^/]+)/([^/]+)/tree/([^/]+)/(.+?)/?$")
_GITHUB_BLOB = re.compile(r"^/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$")


async def files_from_url(url: str, *, inside: bool = False) -> tuple[dict[str, bytes], str]:
    """A skill's files from where it is published: a GitHub directory
    (`github.com/<owner>/<repo>/tree/<ref>/<dir>`), a GitHub or raw link to a
    SKILL.md, or a zip. Returns the files and the address to remember. Every
    address connected to is checked as a custom Connector's is (`egress`):
    Octopus's own network only for an admin (`inside`)."""
    from .connectors import egress

    try:
        url = egress.check_url(url, inside=inside)
    except egress.AddressRefused as e:
        raise SkillError(str(e), 400) from None
    u = urlsplit(url)
    try:
        async with egress.client(inside=inside, timeout=IMPORT_TIMEOUT) as client:
            return await _from(client, url, u)
    except egress.AddressRefused as e:
        raise SkillError(str(e), 403) from None
    except httpx2.HTTPError as e:
        raise SkillError(f"{u.netloc} could not be reached: {e}", 502) from None


async def _from(client: httpx2.AsyncClient, url: str, u: Any) -> tuple[dict[str, bytes], str]:
    if u.netloc == "github.com" and (m := _GITHUB_TREE.match(u.path)):
        owner, repo, ref, directory = m.groups()
        api = f"https://api.github.com/repos/{owner}/{repo}/contents/{directory}?ref={ref}"
        return await _github_dir(client, api, ""), url
    if u.netloc == "github.com" and (m := _GITHUB_BLOB.match(u.path)):
        owner, repo, ref, path = m.groups()
        if posixpath.basename(path) != SKILL_FILE:
            raise SkillError("link to a skill's directory, or to its SKILL.md")
        api = f"https://api.github.com/repos/{owner}/{repo}/contents/{posixpath.dirname(path)}?ref={ref}"
        return await _github_dir(client, api, ""), url
    body = await _fetch(client, url)
    if u.path.lower().endswith(".zip") or body[:4] == b"PK\x03\x04":
        return files_from_zip(body), url
    if posixpath.basename(u.path) == SKILL_FILE or body.lstrip().startswith(b"---"):
        return {SKILL_FILE: body}, url
    raise SkillError("that address holds no skill: a SKILL.md, a zip, or a GitHub directory")


async def _github_dir(client: httpx2.AsyncClient, api: str, prefix: str, depth: int = 0) -> dict[str, bytes]:
    if depth > 4:
        raise SkillError("the skill's directories go too deep")
    r = await client.get(api, headers={"Accept": "application/vnd.github+json"})
    if r.status_code != 200:
        raise SkillError(f"GitHub answered {r.status_code} for that directory", 502)
    entries = r.json()
    if not isinstance(entries, list):
        raise SkillError("that GitHub link is a file, not a skill's directory")
    out: dict[str, bytes] = {}
    for e in entries:
        path = f"{prefix}{e['name']}"
        if e.get("type") == "dir":
            out.update(await _github_dir(client, e["url"], f"{path}/", depth + 1))
        elif e.get("type") == "file" and e.get("download_url"):
            if int(e.get("size") or 0) > MAX_FILE_BYTES:
                raise SkillError(f"{path} is over {MAX_FILE_BYTES // 1024} KB")
            out[path] = await _fetch(client, e["download_url"])
        if len(out) > MAX_FILES:
            raise SkillError(f"a skill has at most {MAX_FILES} files")
    return out


def files_from_zip(data: bytes) -> dict[str, bytes]:
    """A skill's files out of a zip: the directory holding its SKILL.md is the
    skill, whether at the top or one folder down."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise SkillError("that is not a zip") from None
    names = [i for i in z.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")]
    skill_md = sorted((i.filename for i in names if posixpath.basename(i.filename) == SKILL_FILE), key=len)
    if not skill_md:
        raise SkillError("the zip has no SKILL.md")
    root = posixpath.dirname(skill_md[0])
    out: dict[str, bytes] = {}
    for info in names:
        if root and not info.filename.startswith(root + "/"):
            continue
        if info.file_size > MAX_FILE_BYTES:
            raise SkillError(f"{info.filename} is over {MAX_FILE_BYTES // 1024} KB")
        rel = info.filename[len(root) + 1:] if root else info.filename
        out[rel] = z.read(info)
        if len(out) > MAX_FILES:
            raise SkillError(f"a skill has at most {MAX_FILES} files")
    return out


def review(files: dict[str, bytes]) -> dict[str, Any]:
    """What a person reads before a skill from outside is added (§2.4): every
    file, SKILL.md in full, and each script in full, marked as one."""
    parsed, clean = check(files)
    return {
        "name": parsed.name,
        "description": parsed.description,
        "skill_md": clean[SKILL_FILE].decode("utf-8"),
        "files": [
            {
                "path": p,
                "size": len(d),
                "script": is_script(p),
                "text": text_or_none(d) if (is_script(p) or p == SKILL_FILE or len(d) <= 64 * 1024) else None,
            }
            for p, d in clean.items()
        ],
    }


# ------------------------------------------------------------------ the manager


class SkillManager:
    def __init__(self, db: Any) -> None:
        self.db = db
        self._drafts: dict[str, tuple[float, str | None, str, str, dict[str, bytes]]] = {}
        self._laying: dict[str, asyncio.Lock] = {}

    # --- where files are

    @staticmethod
    def _version_dir(user_id: str | None, skill_id: str, version: int) -> str:
        return str(paths_for(user_id).skills / skill_id / f"v{version}")

    async def _write_version(self, user_id: str | None, skill_id: str, version: int, files: dict[str, bytes]) -> None:
        rt = get_runtime()
        root = self._version_dir(user_id, skill_id, version)
        await rt.make_dirs(user_id, root)
        for path, data in files.items():
            full = posixpath.join(root, path)
            await rt.make_dirs(user_id, posixpath.dirname(full))
            await rt.write_file(user_id, full, data)

    async def read_version(self, user_id: str | None, skill_id: str, version: int) -> dict[str, bytes]:
        row = await self.db.get_skill_version(skill_id, version)
        if row is None:
            raise SkillError("No such version", 404)
        rt = get_runtime()
        root = self._version_dir(user_id, skill_id, version)
        return {f["path"]: await rt.read_file(user_id, posixpath.join(root, f["path"])) for f in row["files"]}

    # --- an Agent's skills

    async def _own(self, skill_id: str, user_id: str | None, agent_id: str | None = None) -> dict[str, Any]:
        """A skill of this account's — and, given an Agent, of that Agent's:
        any other answers as not found."""
        skill = await self.db.get_skill(skill_id, user_id)
        if skill is None or (agent_id is not None and skill["agent_id"] != agent_id):
            raise SkillError("Not found", 404)
        return skill

    async def listing(self, agent_id: str, *, archived: bool = False) -> list[dict[str, Any]]:
        return [_public(s) for s in await self.db.list_agent_skills(agent_id, archived=archived)]

    async def detail(
        self, skill_id: str, user_id: str | None, agent_id: str | None = None, version: int | None = None
    ) -> dict[str, Any]:
        skill = await self._own(skill_id, user_id, agent_id)
        n = version or skill["version"]
        files = await self.read_version(user_id, skill_id, n)
        return {
            **_public(skill),
            "shown_version": n,
            "skill_md": files[SKILL_FILE].decode("utf-8", "replace"),
            "files": [
                {"path": p, "size": len(d), "script": is_script(p), "text": text_or_none(d)}
                for p, d in files.items()
            ],
            "versions": [
                {k: v[k] for k in ("version", "author", "note", "created_at")}
                for v in await self.db.list_skill_versions(skill_id)
            ],
        }

    async def create(
        self,
        agent_id: str,
        user_id: str | None,
        files: dict[str, bytes],
        *,
        origin: str,
        origin_detail: str | None = None,
        author: str = "person",
        note: str = "written",
    ) -> dict[str, Any]:
        parsed, clean = check(files)
        if await self.db.get_agent_skill_by_name(agent_id, parsed.name):
            raise SkillError(f"This Agent already has a skill named {parsed.name}", 409)
        skill_id = uuid.uuid4().hex[:12]
        await self._write_version(user_id, skill_id, 1, clean)
        await self.db.create_skill(
            skill_id=skill_id, user_id=user_id, agent_id=agent_id, name=parsed.name,
            description=parsed.description, origin=origin, origin_detail=origin_detail, author=author,
            files=manifest(clean), note=note, now=_now(),
        )
        return await self._own(skill_id, user_id)

    async def update(
        self,
        skill_id: str,
        user_id: str | None,
        files: dict[str, bytes],
        *,
        agent_id: str | None = None,
        author: str = "person",
        note: str = "written",
    ) -> dict[str, Any]:
        skill = await self._own(skill_id, user_id, agent_id)
        if skill["archived"]:
            raise SkillError("Restore it first: it is archived", 409)
        parsed, clean = check(files)
        other = await self.db.get_agent_skill_by_name(skill["agent_id"], parsed.name)
        if other and other["id"] != skill_id:
            raise SkillError(f"This Agent already has a skill named {parsed.name}", 409)
        current = await self.read_version(user_id, skill_id, skill["version"])
        if current == clean:
            return skill
        n = skill["version"] + 1
        await self._write_version(user_id, skill_id, n, clean)
        await self.db.add_skill_version(
            skill_id, version=n, name=parsed.name, description=parsed.description,
            author=author, files=manifest(clean), note=note, now=_now(),
        )
        return await self._own(skill_id, user_id)

    async def restore(
        self, skill_id: str, user_id: str | None, version: int, *, agent_id: str | None = None, author: str = "person"
    ) -> dict[str, Any]:
        """A version written back as the newest: kept as a new version, so the
        restore can be undone the same way."""
        await self._own(skill_id, user_id, agent_id)
        files = await self.read_version(user_id, skill_id, version)
        return await self.update(skill_id, user_id, files, author=author, note=f"restored from v{version}")

    async def set_enabled(self, skill_id: str, user_id: str | None, agent_id: str, enabled: bool) -> dict[str, Any]:
        """Off: kept with the Agent, not given to its engine."""
        await self._own(skill_id, user_id, agent_id)
        await self.db.set_skill_enabled(skill_id, enabled, _now())
        return await self._own(skill_id, user_id)

    async def archive(self, skill_id: str, user_id: str | None, agent_id: str | None = None) -> dict[str, Any]:
        await self._own(skill_id, user_id, agent_id)
        await self.db.set_skill_archived(skill_id, True, _now())
        return await self._own(skill_id, user_id)

    async def unarchive(self, skill_id: str, user_id: str | None, agent_id: str | None = None) -> dict[str, Any]:
        skill = await self._own(skill_id, user_id, agent_id)
        if await self.db.get_agent_skill_by_name(skill["agent_id"], skill["name"]):
            raise SkillError(f"This Agent has another live skill named {skill['name']}", 409)
        await self.db.set_skill_archived(skill_id, False, _now())
        return await self._own(skill_id, user_id)

    # --- import, through a review

    def _keep_draft(self, user_id: str | None, agent_id: str, source: str, files: dict[str, bytes]) -> str:
        now = time.monotonic()
        self._drafts = {k: v for k, v in self._drafts.items() if now - v[0] < DRAFT_SECONDS}
        draft = uuid.uuid4().hex
        self._drafts[draft] = (now, user_id, agent_id, source, files)
        return draft

    async def preview_url(self, agent_id: str, user_id: str | None, url: str, *, inside: bool = False) -> dict[str, Any]:
        files, source = await files_from_url(url, inside=inside)
        shown = review(files)
        return {**shown, "source": source, "draft": self._keep_draft(user_id, agent_id, source, files)}

    def preview_zip(self, agent_id: str, user_id: str | None, data: bytes, filename: str) -> dict[str, Any]:
        files = files_from_zip(data)
        shown = review(files)
        return {**shown, "source": filename, "draft": self._keep_draft(user_id, agent_id, filename, files)}

    async def add_draft(self, agent_id: str, user_id: str | None, draft: str) -> dict[str, Any]:
        kept = self._drafts.get(draft)
        if (
            kept is None
            or kept[1] != user_id
            or kept[2] != agent_id
            or time.monotonic() - kept[0] >= DRAFT_SECONDS
        ):
            raise SkillError("That review has expired; import it again", 410)
        _, _, _, source, files = self._drafts.pop(draft)
        return await self.create(
            agent_id, user_id, files, origin="import", origin_detail=source, note=f"imported from {source}"
        )

    # --- an Agent's own writing (§6)

    @staticmethod
    def agent_may_change(skill: dict[str, Any], agent_id: str) -> bool:
        """An Agent changes only its own skills an Agent wrote: what its person
        wrote or brought in, it proposes."""
        return skill["agent_id"] == agent_id and skill["origin"] == "agent"

    async def agent_write(self, agent_id: str, user_id: str | None, files: dict[str, bytes]) -> dict[str, Any]:
        parsed, clean = check(files)
        existing = await self.db.get_agent_skill_by_name(agent_id, parsed.name)
        if existing is None:
            skill = await self.create(agent_id, user_id, clean, origin="agent", origin_detail=agent_id, author=agent_id)
            return {"skill": _public(skill), "change": "new", "version": 1, "previous": None}
        if not self.agent_may_change(existing, agent_id):
            raise SkillError(
                f"{parsed.name} is not yours to change: propose it instead (`octox skills propose`)", 403
            )
        before = existing["version"]
        skill = await self.update(existing["id"], user_id, clean, author=agent_id)
        return {
            "skill": _public(skill),
            "change": "changed" if skill["version"] != before else "unchanged",
            "version": skill["version"],
            "previous": before if skill["version"] != before else None,
        }

    async def propose(
        self, agent_id: str, session_id: str | None, user_id: str | None, files: dict[str, bytes]
    ) -> dict[str, Any]:
        parsed, clean = check(files)
        existing = await self.db.get_agent_skill_by_name(agent_id, parsed.name)
        proposal = {
            "id": uuid.uuid4().hex[:12],
            "user_id": user_id,
            "skill_id": existing["id"] if existing else None,
            "agent_id": agent_id,
            "session_id": session_id,
            "name": parsed.name,
            "files": {p: base64.b64encode(d).decode() for p, d in clean.items()},
            "created_at": _now(),
        }
        await self.db.save_skill_proposal(proposal)
        return {"proposal": proposal["id"], "name": parsed.name, "change": "changed" if existing else "new"}

    async def proposals(self, agent_id: str) -> list[dict[str, Any]]:
        return [
            {k: p[k] for k in ("id", "skill_id", "agent_id", "session_id", "name", "state", "created_at")}
            for p in await self.db.list_skill_proposals(agent_id)
        ]

    async def _proposal_row(self, proposal_id: str, user_id: str | None, agent_id: str | None) -> dict[str, Any]:
        p = await self.db.get_skill_proposal(proposal_id, user_id)
        if p is None or (agent_id is not None and p["agent_id"] != agent_id):
            raise SkillError("Not found", 404)
        return p

    async def proposal(self, proposal_id: str, user_id: str | None, agent_id: str | None = None) -> dict[str, Any]:
        p = await self._proposal_row(proposal_id, user_id, agent_id)
        files = {k: base64.b64decode(v) for k, v in p["files"].items()}
        shown = review(files)
        current = None
        if p["skill_id"]:
            skill = await self.db.get_skill(p["skill_id"], user_id)
            if skill:
                cur = await self.read_version(user_id, skill["id"], skill["version"])
                current = {path: text_or_none(d) for path, d in cur.items()}
        return {**{k: p[k] for k in ("id", "skill_id", "agent_id", "session_id", "state", "created_at")}, **shown, "current": current}

    async def decide(
        self, proposal_id: str, user_id: str | None, accept: bool, agent_id: str | None = None
    ) -> dict[str, Any]:
        p = await self._proposal_row(proposal_id, user_id, agent_id)
        if p["state"] != "open":
            raise SkillError(f"It was already {p['state']}", 409)
        result: dict[str, Any] = {"state": "declined"}
        if accept:
            files = {k: base64.b64decode(v) for k, v in p["files"].items()}
            target = await self.db.get_skill(p["skill_id"], user_id) if p["skill_id"] else None
            if target and not target["archived"] and target["agent_id"] == p["agent_id"]:
                skill = await self.update(target["id"], user_id, files, author=p["agent_id"], note="proposed, accepted")
            else:
                skill = await self.create(
                    p["agent_id"], user_id, files, origin="agent", origin_detail=p["agent_id"],
                    author=p["agent_id"], note="proposed, accepted",
                )
            result = {"state": "accepted", "skill": _public(skill)}
        await self.db.set_skill_proposal_state(proposal_id, result["state"])
        return result

    # --- from the account-library build

    async def migrate_per_agent(self) -> dict[str, int]:
        """Once, on a database from the build where skills were an account
        library given to Agents: each skill becomes the Agent's it was given to
        — copied, files and all, for each further Agent — and one given to
        nobody is archived, since there is no library to keep it in."""
        moved = {"claimed": 0, "copied": 0, "archived": 0}
        if await self.db.skills_migration_done():
            return moved
        rt = get_runtime()
        for skill in await self.db.legacy_skill_holders():
            holders = skill["holders"]
            if not holders:
                await self.db.set_skill_archived(skill["id"], True, _now())
                moved["archived"] += 1
                continue
            first, *rest = holders
            await self.db.claim_skill(skill["id"], first["agent_id"], first["enabled"])
            moved["claimed"] += 1
            user_id = skill["user_id"]
            for holder in rest:
                new_id = uuid.uuid4().hex[:12]
                for v in await self.db.list_skill_versions(skill["id"]):
                    await rt.copy(
                        user_id,
                        self._version_dir(user_id, skill["id"], v["version"]),
                        self._version_dir(user_id, new_id, v["version"]),
                    )
                await self.db.copy_skill_rows(skill["id"], new_id, holder["agent_id"], holder["enabled"])
                moved["copied"] += 1
        await self.db.mark_skills_migration_done()
        return moved

    # --- what Agents already had, in their engine's own place

    async def _engine_skill_dirs(self, agent: dict[str, Any]) -> list[tuple[str, str]]:
        """Each skill directory the Agent's engine reads by itself from its
        sign-in's home (`RuntimeProfile.own_skill_dirs`), with where it is: the
        skills it has today without Octopus giving them. A directory whose name
        starts with a dot is the engine's own (Codex's `.system`), not one of
        its person's."""
        from .harness.registry import get_harness

        user_id = agent.get("user_id")
        try:
            profile = get_harness(agent.get("backend") or "claude-code").profile
        except Exception:
            return []
        home: str | None = None
        cred = agent.get("credential_id")
        if cred and profile.credential_home is not None:
            home = profile.credential_home(user_id, cred)
        rt = get_runtime()
        found: list[tuple[str, str]] = []
        for _source, directory in profile.own_skill_dirs(home):
            if directory.startswith("~/"):
                directory = posixpath.join(await rt.home(user_id), directory[2:])
            try:
                entries = await rt.list_dir(user_id, directory)
            except OSError:
                continue
            for e in sorted(entries, key=lambda e: e.name):
                if e.kind == "dir" and not e.name.startswith("."):
                    found.append((e.name, posixpath.join(directory, e.name)))
        return found

    async def _read_tree(self, user_id: str | None, root: str) -> dict[str, bytes]:
        """A skill directory's files, by path under it; dotfiles left out, as an
        Agent's own write leaves them. Stops past MAX_FILES, which `check`
        then refuses."""
        rt = get_runtime()
        out: dict[str, bytes] = {}

        async def walk(rel: str) -> None:
            for e in sorted(await rt.list_dir(user_id, posixpath.join(root, rel)), key=lambda e: e.name):
                if e.name.startswith(".") or len(out) > MAX_FILES:
                    continue
                path = posixpath.join(rel, e.name) if rel else e.name
                if e.kind == "dir":
                    await walk(path)
                elif e.kind == "file":
                    out[path] = await rt.read_file(user_id, posixpath.join(root, path))

        await walk("")
        return out

    async def adopt_engine_skills(self) -> dict[str, int]:
        """Once per install: what each Agent's engine already gave it from its
        own place — a skill in Claude Code's `~/.claude/skills`, a Codex or
        Antigravity sign-in's — becomes a skill of that Agent's, so nothing an
        Agent used before skills were its own is lost (Archer, 2026-12-13). Each
        is copied whole, marked as brought in from where it was; the original is
        not touched, since it is the engine's and may be shared. One the Agent
        already has by name is left as it is; one that is not a skill
        (`check`) is passed by, and logged."""
        done = {"adopted": 0, "kept": 0, "refused": 0}
        if await self.db.engine_skills_adopted():
            return done
        agents = await self.db.load_agents(user_id=UNSCOPED)  # unscoped: once at boot, every account's Agents
        for agent in agents:
            for _name, directory in await self._engine_skill_dirs(agent):
                user_id = agent.get("user_id")
                try:
                    files = await self._read_tree(user_id, directory)
                    parsed, clean = check(files)
                except (OSError, SkillError) as e:
                    logger.warning("skills: %s for %s is not a skill to adopt: %s", directory, agent["id"], e)
                    done["refused"] += 1
                    continue
                if await self.db.get_agent_skill_by_name(agent["id"], parsed.name):
                    done["kept"] += 1
                    continue
                await self.create(
                    agent["id"], user_id, clean, origin="import", origin_detail=directory,
                    note=f"brought in from {directory}",
                )
                done["adopted"] += 1
        await self.db.mark_engine_skills_adopted()
        return done

    async def engine_skills(self, agent: dict[str, Any], user_id: str | None) -> dict[str, Any]:
        """The skills an Agent's engine has of its own (§2.3), read only: what
        it finds besides what Octopus gives it, and where each comes from."""
        from .harness.registry import get_harness

        try:
            profile = get_harness(agent.get("backend") or "claude-code").profile
        except Exception:
            return {"skills": [], "workdir": ""}
        home: str | None = None
        cred = agent.get("credential_id")
        if cred and profile.credential_home is not None:
            home = profile.credential_home(user_id, cred)
        rt = get_runtime()
        found: list[dict[str, str]] = []
        for source, directory in profile.own_skill_dirs(home):
            if directory.startswith("~/"):
                directory = posixpath.join(await rt.home(user_id), directory[2:])
            try:
                entries = await rt.list_dir(user_id, directory)
            except OSError:
                continue
            for e in sorted(entries, key=lambda e: e.name):
                if e.kind != "dir" or e.name.startswith("."):
                    continue
                try:
                    text = (await rt.read_file(user_id, posixpath.join(directory, e.name, SKILL_FILE))).decode("utf-8")
                    parsed = front_matter(text)
                except (OSError, UnicodeDecodeError, SkillError):
                    continue
                found.append({"name": parsed.name, "description": parsed.description, "source": source})
        return {"skills": found, "workdir": profile.workdir_skills}

    # --- the skills every Agent is given (platform-skills.md)

    async def builtins(self, agent_id: str, user_id: str | None) -> list[dict[str, Any]]:
        """Each skill Octopus ships, as this Agent has it: on or off, whether
        its runtime has what the skill needs (and what it lacks), and whether
        an own skill of the same name stands in for it."""
        from . import bundled_skills

        off = await self.db.builtin_skills_off(agent_id)
        out: list[dict[str, Any]] = []
        for b in bundled_skills.BUNDLED_SKILLS:
            try:
                parsed = front_matter((await bundled_skills.files(b.name))[SKILL_FILE].decode("utf-8"))
            except (OSError, KeyError, UnicodeDecodeError, SkillError):
                logger.exception("skills: the built-in skill %s cannot be read", b.name)
                continue
            lacks = await bundled_skills.missing(user_id, b)
            own = await self.db.get_agent_skill_by_name(agent_id, b.name)
            out.append({
                "name": parsed.name,
                "description": parsed.description,
                "enabled": b.name not in off,
                "available": not lacks,
                "needs": [bundled_skills.REQUIREMENT_SAID.get(r, r) for r in lacks],
                "replaced_by": own["id"] if own else None,
            })
        return out

    async def builtin_detail(self, name: str) -> dict[str, Any]:
        """A built-in skill's SKILL.md and files, to be read."""
        from . import bundled_skills

        if bundled_skills.shipped(name) is None:
            raise SkillError("No such built-in skill", 404)
        found = await bundled_skills.files(name)
        parsed = front_matter(found[SKILL_FILE].decode("utf-8"))
        return {
            "name": parsed.name,
            "description": parsed.description,
            "skill_md": found[SKILL_FILE].decode("utf-8", "replace"),
            "files": [
                {"path": p, "size": len(d), "script": is_script(p), "text": text_or_none(d)}
                for p, d in sorted(found.items(), key=lambda kv: (kv[0] != SKILL_FILE, kv[0]))
            ],
        }

    async def set_builtin(self, agent_id: str, name: str, enabled: bool) -> None:
        from . import bundled_skills

        if bundled_skills.shipped(name) is None:
            raise SkillError("No such built-in skill", 404)
        await self.db.set_builtin_skill_enabled(agent_id, name, enabled)

    async def copy_builtin(self, agent_id: str, user_id: str | None, name: str) -> dict[str, Any]:
        """The built-in skill as the Agent's own, to be changed: the copy
        stands in for it from the next turn, and archiving the copy gives the
        built-in one back."""
        from . import bundled_skills

        if bundled_skills.shipped(name) is None:
            raise SkillError("No such built-in skill", 404)
        return await self.create(
            agent_id, user_id, dict(await bundled_skills.files(name)), origin="import",
            origin_detail=f"Octopus's built-in {name}", note=f"copied from Octopus's built-in {name}",
        )

    async def _given_builtins(self, agent_id: str, user_id: str | None) -> list[dict[str, Any]]:
        """The built-in skills this Agent's turn is given: switched on, its
        runtime has what each needs, and no own skill of its name is live."""
        from . import bundled_skills

        return [
            {"name": b["name"], "description": b["description"], "files": await bundled_skills.files(b["name"])}
            for b in await self.builtins(agent_id, user_id)
            if b["enabled"] and b["available"] and b["replaced_by"] is None
        ]

    # --- to the engine, per turn (§5)

    async def lay_out(self, agent_id: str, user_id: str | None) -> tuple[str | None, list[dict[str, str]]]:
        """The Agent's enabled skills, laid out in its own directory as a
        plugin, rewritten only when what it should hold changed. Returns the
        directory (None when the Agent has no skills) and, per skill, its name,
        description and the path of its SKILL.md — what an engine that is told
        its skills reads."""
        from . import bundled_skills

        rows = [s for s in await self.db.list_agent_skills(agent_id) if s["enabled"]]
        builtin = await self._given_builtins(agent_id, user_id)
        root = str(agent_state_dir(agent_id, user_id) / "skills")
        lock = self._laying.setdefault(agent_id, asyncio.Lock())
        async with lock:
            rt = get_runtime()
            # A built-in skill is in the stamp by what its files are, so an
            # upgrade that changes one rewrites the layout as a new version does.
            wanted = sorted(
                [(s["id"], s["version"]) for s in rows]
                + [(f"builtin:{b['name']}", bundled_skills.digest(b["files"])) for b in builtin]
            )
            stamp_path = posixpath.join(root, STAMP)
            try:
                have = json.loads(await rt.read_file(user_id, stamp_path))
            except (OSError, ValueError):
                have = None
            if have != [list(w) for w in wanted]:
                await rt.remove(user_id, root, recursive=True)
                if rows or builtin:
                    await rt.make_dirs(user_id, posixpath.join(root, ".claude-plugin"))
                    await rt.write_file(
                        user_id,
                        posixpath.join(root, ".claude-plugin", "plugin.json"),
                        json.dumps({
                            "name": PLUGIN_NAME,
                            "version": "1.0.0",
                            "description": "The skills this Octopus Agent was given",
                        }).encode(),
                    )
                    for s in rows:
                        files = await self.read_version(user_id, s["id"], s["version"])
                        for path, data in files.items():
                            full = posixpath.join(root, "skills", s["name"], path)
                            await rt.make_dirs(user_id, posixpath.dirname(full))
                            await rt.write_file(user_id, full, data)
                    for b in builtin:
                        for path, data in b["files"].items():
                            full = posixpath.join(root, "skills", b["name"], path)
                            await rt.make_dirs(user_id, posixpath.dirname(full))
                            await rt.write_file(user_id, full, data)
                    await rt.write_file(user_id, stamp_path, json.dumps(wanted).encode())
        listed = [
            {
                "name": s["name"],
                "description": s["description"],
                "path": posixpath.join(root, "skills", s["name"], SKILL_FILE),
                "version": str(s["version"]),
            }
            for s in rows
        ] + [
            {
                "name": b["name"],
                "description": b["description"],
                "path": posixpath.join(root, "skills", b["name"], SKILL_FILE),
                "version": "built in",
            }
            for b in builtin
        ]
        return (root if rows or builtin else None), listed


def _public(skill: dict[str, Any]) -> dict[str, Any]:
    return {
        k: skill[k]
        for k in (
            "id", "agent_id", "name", "description", "origin", "origin_detail", "version",
            "enabled", "archived", "created_at", "updated_at",
        )
    }


def files_from_json(raw: dict[str, Any]) -> dict[str, bytes]:
    """`{path: text}` or `{path: {"base64": …}}`, as the API takes a skill's
    files: text for what is text, base64 for anything else."""
    out: dict[str, bytes] = {}
    for path, value in raw.items():
        if isinstance(value, str):
            out[path] = value.encode("utf-8")
        elif isinstance(value, dict) and isinstance(value.get("base64"), str):
            try:
                out[path] = base64.b64decode(value["base64"], validate=True)
            except ValueError:
                raise SkillError(f"{path} is not base64") from None
        else:
            raise SkillError(f"{path}: give a file as text, or as {{\"base64\": …}}")
    return out
