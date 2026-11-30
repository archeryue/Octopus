"""What a file is, for showing it (server/file_kinds.py;
apps-in-the-conversation.md §3.3).

Pure functions of a name, so the safety property is checkable on its own:
nothing a user or an agent can name is ever answered inline as something a
browser would run.
"""

from __future__ import annotations

import pytest

from server.file_kinds import (
    EXT_KINDS,
    IMAGE_TYPES,
    INLINE_SAFE_TYPES,
    RENDER_LIMIT_BYTES,
    describe,
    disposition_for,
    kind_of,
    mime_for,
    renderable,
)


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("plan.md", "markdown"),
        ("main.PY", "code"),
        ("Dockerfile", "code"),
        (".gitignore", "code"),
        ("app.log", "text"),
        ("shot.JPG", "image"),
        ("logo.svg", "image"),
        ("deck.pdf", "pdf"),
        ("archive.zip", "file"),
        ("report.docx", "file"),
        ("no-extension", "file"),
    ],
)
def test_kind_of(name: str, kind: str) -> None:
    assert kind_of(name) == kind


def test_every_image_extension_has_its_type_written_out() -> None:
    """A type decides whether an answer may be inline, so it is never left
    to the platform's mimetypes database (which lacks `.webp` on some)."""
    assert set(IMAGE_TYPES) == {ext for ext, kind in EXT_KINDS.items() if kind == "image"}


def test_every_text_like_kind_is_served_as_plain_text() -> None:
    for name in ("page.html", "script.js", "styles.css", "data.json", "notes.txt"):
        assert mime_for(name, kind_of(name)) == "text/plain; charset=utf-8", name


def test_an_unrenderable_file_keeps_its_real_type_for_save_as() -> None:
    assert mime_for("archive.zip", "file") == "application/zip"
    assert mime_for("mystery", "file") == "application/octet-stream"


def test_only_text_has_a_size_limit() -> None:
    assert renderable("markdown", RENDER_LIMIT_BYTES)
    assert not renderable("markdown", RENDER_LIMIT_BYTES + 1)
    assert renderable("image", RENDER_LIMIT_BYTES * 50)
    assert renderable("pdf", RENDER_LIMIT_BYTES * 50)
    assert not renderable("file", 1)


@pytest.mark.parametrize(
    "name",
    ["shot.png", "photo.jpeg", "anim.gif", "pic.webp", "deck.pdf"],
)
def test_raster_images_and_pdfs_are_shown_inline(name: str) -> None:
    mime = mime_for(name, kind_of(name))
    assert disposition_for(mime, download=False) == "inline"
    assert disposition_for(mime, download=True) == "attachment"


@pytest.mark.parametrize(
    "name",
    ["logo.svg", "page.html", "page.htm", "script.js", "notes.md", "archive.zip", "x.xhtml"],
)
def test_nothing_that_could_run_is_ever_inline(name: str) -> None:
    mime = mime_for(name, kind_of(name))
    assert disposition_for(mime, download=False) == "attachment", (name, mime)


def test_no_scriptable_type_is_on_the_inline_list() -> None:
    scriptable = {"text/html", "image/svg+xml", "application/xhtml+xml", "text/javascript", "application/xml"}
    assert not (scriptable & INLINE_SAFE_TYPES)


def test_a_declared_parameter_does_not_change_the_decision() -> None:
    assert disposition_for("image/png; charset=binary", download=False) == "inline"
    assert disposition_for("IMAGE/PNG", download=False) == "inline"


def test_describe_says_what_opening_the_bytes_url_would_do() -> None:
    """`inline` is the disposition the bytes route answers, so a client never
    keeps its own copy of the safe-type list."""
    assert describe("a/shot.png", "shot.png", 10).inline
    assert describe("deck.pdf", "deck.pdf", 10).inline
    svg = describe("logo.svg", "logo.svg", 10)
    assert (svg.kind, svg.renderable, svg.inline) == ("image", True, False)
    big = describe("notes.md", "notes.md", RENDER_LIMIT_BYTES + 1)
    assert (big.renderable, big.inline) == (False, False)
