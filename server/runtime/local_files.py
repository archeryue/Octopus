"""LocalRuntime's file operations (runtime-providers.md §12): this box's disk.

Each is the `pathlib` / `shutil` call the server used to make itself, moved
onto a worker thread so a large read or a tree copy does not stall the event
loop. Errors are the builtin `OSError` subclasses those calls already raise —
the same vocabulary a remote provider maps its own errors onto.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat as stat_mod
import tempfile
from pathlib import Path

from .base import DirEntry, FileKind, FileStat


def absolute(path: str) -> Path:
    """`path` as a `Path`, refusing a relative one: a relative path means
    something different on every machine, so no operation takes one."""
    p = Path(path)
    if not p.is_absolute():
        raise ValueError(f"runtime paths are absolute, got {path!r}")
    return p


def _kind(mode: int) -> FileKind:
    if stat_mod.S_ISREG(mode):
        return "file"
    if stat_mod.S_ISDIR(mode):
        return "dir"
    return "other"


def _stat(path: str) -> FileStat | None:
    try:
        st = absolute(path).stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return FileStat(
        kind=_kind(st.st_mode), size=st.st_size, mtime=st.st_mtime,
        mode=stat_mod.S_IMODE(st.st_mode),
    )


def _read(path: str, offset: int, length: int) -> bytes:
    p = absolute(path)
    if offset < 0:
        raise ValueError("offset must be >= 0")
    with p.open("rb") as fh:
        if offset:
            fh.seek(offset)
        return fh.read() if length < 0 else fh.read(length)


def _write(path: str, data: bytes, mode: int | None) -> None:
    """Atomically: a temp file beside the target, then `os.replace`, so a
    reader never sees half a file and a crash never leaves one."""
    p = absolute(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _append(path: str, data: bytes) -> None:
    p = absolute(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("ab") as fh:
        fh.write(data)


def _list(path: str) -> list[DirEntry]:
    p = absolute(path)
    out = []
    with os.scandir(p) as it:
        for entry in it:
            try:
                st = entry.stat()
            except FileNotFoundError:
                continue  # gone between listing and stat
            out.append(
                DirEntry(name=entry.name, kind=_kind(st.st_mode), size=st.st_size, mtime=st.st_mtime)
            )
    out.sort(key=lambda e: e.name)
    return out


def _glob(root: str, pattern: str) -> list[str]:
    p = absolute(root)
    if not p.is_dir():
        return []
    return sorted(str(m) for m in p.glob(pattern))


def _remove(path: str, recursive: bool) -> bool:
    p = absolute(path)
    if p.is_symlink() or p.is_file():
        p.unlink()
        return True
    if p.is_dir():
        if recursive:
            shutil.rmtree(p)
        else:
            p.rmdir()
        return True
    if p.exists():  # a socket, a fifo
        p.unlink()
        return True
    return False


def _copy(src: str, dst: str) -> None:
    s, d = absolute(src), absolute(dst)
    if d.exists() or d.is_symlink():
        raise FileExistsError(str(d))
    d.parent.mkdir(parents=True, exist_ok=True)
    if s.is_dir():
        # Symlinks copied as links, never followed: a link out of the tree
        # must not become a copy of whatever it points at.
        shutil.copytree(s, d, symlinks=True)
    else:
        shutil.copy2(s, d, follow_symlinks=False)


def _rename(src: str, dst: str) -> None:
    s, d = absolute(src), absolute(dst)
    d.parent.mkdir(parents=True, exist_ok=True)
    os.replace(s, d)


class LocalFiles:
    """The file half of `LocalRuntime`; the tenant names nothing on one box,
    where every tenant's files are on the same disk."""

    async def stat(self, path: str) -> FileStat | None:
        return await asyncio.to_thread(_stat, path)

    async def realpath(self, path: str) -> str:
        return await asyncio.to_thread(lambda: os.path.realpath(absolute(path)))

    async def read_file(self, path: str, *, offset: int = 0, length: int = -1) -> bytes:
        return await asyncio.to_thread(_read, path, offset, length)

    async def write_file(self, path: str, data: bytes, *, mode: int | None = None) -> None:
        await asyncio.to_thread(_write, path, data, mode)

    async def append_file(self, path: str, data: bytes) -> None:
        await asyncio.to_thread(_append, path, data)

    async def list_dir(self, path: str) -> list[DirEntry]:
        return await asyncio.to_thread(_list, path)

    async def glob(self, root: str, pattern: str) -> list[str]:
        return await asyncio.to_thread(_glob, root, pattern)

    async def make_dirs(self, path: str) -> None:
        await asyncio.to_thread(lambda: absolute(path).mkdir(parents=True, exist_ok=True))

    async def remove(self, path: str, *, recursive: bool = False) -> bool:
        return await asyncio.to_thread(_remove, path, recursive)

    async def copy(self, src: str, dst: str) -> None:
        await asyncio.to_thread(_copy, src, dst)

    async def rename(self, src: str, dst: str) -> None:
        await asyncio.to_thread(_rename, src, dst)
