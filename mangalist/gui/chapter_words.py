"""GUI wording for MangaList's built-in extension host (chapter downloads). No Qt."""

from __future__ import annotations

from typing import Optional

from ..downloads import chapter_backend
from ..downloads.contracts import CHAPTER_BACKEND_EXTENSIONS

#: The Download sources card is "Chapter sources".
CARD_TITLE = "Chapter sources"


def backend_key(backend=None) -> str:
    """Always ``'extensions'`` (Built-in extensions is the sole chapter backend)."""
    return CHAPTER_BACKEND_EXTENSIONS


def is_builtin(backend=None) -> bool:
    return True


def label_of(backend=None) -> str:
    """The label for Built-in extensions."""
    return chapter_backend.LABELS[CHAPTER_BACKEND_EXTENSIONS]


def program(backend=None) -> str:
    """What a sentence calls the program: ``'the extension host'``."""
    return chapter_backend.NAMES[CHAPTER_BACKEND_EXTENSIONS]


def reword_for(builtin: bool, text: Optional[str]) -> Optional[str]:
    """Reword any legacy Suwayomi wording for the built-in extension host."""
    if text and "Suwayomi sources" in text:
        text = text.replace("Suwayomi sources", CARD_TITLE.lower())
    if text and "Suwayomi source" in text:
        text = text.replace("Suwayomi source", "chapter source")
    if text and "Suwayomi · " in text:
        text = text.replace("Suwayomi · ", f"{chapter_backend.LABELS[CHAPTER_BACKEND_EXTENSIONS]} · ")
    return chapter_backend.wording(text, True)


def reword(backend, text: Optional[str]) -> Optional[str]:
    """Reword *text* for the built-in extension host."""
    return reword_for(True, text)
