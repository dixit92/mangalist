"""MangaList's chapter download backend (Built-in extensions) and the ONE place its client is built. No Qt.

Chapters are downloaded through MangaList's built-in extension host (``extension-host/``: Mihon / Tachiyomi extensions
on a JVM), reached through its ``/compat`` API by :class:`mangalist.services.extensions.compat.ExtensionsChapterClient`.
:func:`client_from_connection` builds that client for the GUI backend, the downloads job, the find pass, the chapter
check and Add a series.

Historical database rows from when external Suwayomi was supported may still carry ``backend = 'suwayomi'`` (or empty)
in the ledger; :func:`name_of_backend` keeps reading those cleanly.
"""

from __future__ import annotations

from typing import Optional

from .contracts import CHAPTER_BACKEND_EXTENSIONS, CHAPTER_BACKEND_SUWAYOMI, ChapterClient, SuwayomiConnection

LABELS = {CHAPTER_BACKEND_EXTENSIONS: "Built-in extensions"}
#: What a message calls the program that answers.
NAMES = {CHAPTER_BACKEND_EXTENSIONS: "the extension host", CHAPTER_BACKEND_SUWAYOMI: "Suwayomi"}


def client_from_connection(conn: SuwayomiConnection, **kwargs) -> ChapterClient:
    """The built-in extension host's chapter client (``/compat``)."""
    from ..services.extensions.compat import client_from_connection as extensions_client

    return extensions_client(conn, **kwargs)


def name_of(conn: Optional[SuwayomiConnection] = None) -> str:
    return "the extension host"


def is_builtin(client=None) -> bool:
    """Always True: Built-in extensions is the sole chapter backend."""
    return True


def backend_of(client=None) -> str:
    """Always :data:`CHAPTER_BACKEND_EXTENSIONS`."""
    return CHAPTER_BACKEND_EXTENSIONS


def name_of_backend(backend: Optional[str]) -> str:
    """Human-readable backend name (defaults to ``'the extension host'``; preserves ``'Suwayomi'`` for historical rows)."""
    return NAMES.get(backend or CHAPTER_BACKEND_EXTENSIONS, "the extension host")


def record_extra(client) -> dict:
    """What a chapter record keeps about the program's database besides its ids: the extension host's database id
    (``host_instance``) when the host reports one."""
    instance = host_instance(client)
    return {"host_instance": instance} if instance else {}


def host_instance(client) -> str:
    """The id of the extension host's database *client* talks to ('' from a host too old to report one)."""
    fn = getattr(client, "instance", None)
    if not callable(fn):
        return ""
    try:
        return str(fn() or "")
    except Exception:  # noqa: BLE001 - asked again at the next call; nothing is compared without it
        return ""


_WORDING = (("Settings > Connected services > Suwayomi", "Settings > Connected services > Built-in extensions"),
            ("Suwayomi's settings", "the extension host's settings"), ("Suwayomi's", "the extension host's"),
            ("Suwayomi", "the extension host"))


def wording(text: Optional[str], builtin: bool = True) -> Optional[str]:
    """Reword any legacy Suwayomi wording for the built-in extension host."""
    if not text or not builtin or "Suwayomi" not in text:
        return text
    for old, new in _WORDING:
        text = text.replace(old, new)
    text = text[:1].upper() + text[1:] if text.startswith("the extension host") else text
    return text.replace(". the extension host", ". The extension host")


def not_set_up(builtin: bool = True) -> str:
    """The sentence for "no chapter client can be built" (where the owner sets it up)."""
    return "the extension host is not set up yet (Settings > Connected services > Built-in extensions)"
