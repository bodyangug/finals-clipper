"""File names typed by hand: what Windows accepts, or a message that says what is wrong."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

FORBIDDEN = '<>:"/\\|?*'
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}
MAX_STEM = 150


def clean_stem(text: str, suffix: str) -> str:
    """The file name for `text`, without `suffix`; ValueError (in Russian) if Windows refuses it.

    A trailing `suffix` typed along with the name is dropped; so are spaces and dots at the end,
    which Windows drops by itself.
    """
    stem = text.strip()
    if suffix and stem.lower().endswith(suffix.lower()):
        stem = stem[: -len(suffix)]
    stem = stem.rstrip(" .")
    if not stem:
        raise ValueError("пустое имя")
    bad = sorted({c for c in stem if c in FORBIDDEN or ord(c) < 32})
    if bad:
        shown = " ".join(c if ord(c) >= 32 else "?" for c in bad)
        raise ValueError(f"в имени нельзя использовать: {shown}")
    if stem.split(".")[0].upper() in RESERVED:
        raise ValueError(f"имя {stem} занято Windows")
    if len(stem) > MAX_STEM:
        raise ValueError(f"имя длиннее {MAX_STEM} символов")
    return stem


def move(src: Path, dest: Path, *, tries: int = 5, wait_s: float = 0.2) -> None:
    """Rename, retrying a moment while another reader lets go (the page's player, a preview)."""
    for attempt in range(tries):
        try:
            src.rename(dest)
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(wait_s)


def remove(path: Path, *, tries: int = 5, wait_s: float = 0.2) -> None:
    """Delete, with the same retries as `move`."""
    for attempt in range(tries):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(wait_s)


def free_name(dest: Path, src: Path) -> bool:
    """Whether `dest` can take `src`'s place: nothing there, or the same file in another case."""
    if not dest.exists():
        return True
    with contextlib.suppress(OSError):
        return dest.samefile(src)
    return False
