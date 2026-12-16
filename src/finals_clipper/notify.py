"""Windows notifications from the tray icon: a match's clips, a clip saved with the hotkey.

The tray registers how to show one (`set_sink`); without a tray (the console app, tests)
a notification is only logged. Never raises: a notification is never worth a failure.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

_sink: Callable[[str, str], None] | None = None
_lock = threading.Lock()


def set_sink(sink: Callable[[str, str], None] | None) -> None:
    """`sink(title, text)` shows a notification; None: log only."""
    global _sink
    with _lock:
        _sink = sink


def notify(title: str, text: str) -> None:
    from finals_clipper.i18n import tr

    log.info("notification: %s: %s", title, text)
    title, text = tr(title), tr(text)
    with _lock:
        sink = _sink
    if sink is None:
        return
    try:
        sink(title, text)
    except Exception:
        log.exception("could not show a notification")


def plural(n: int, one: str, few: str, many: str) -> str:
    """The Russian form for `n`: 1 клип, 2 клипа, 5 клипов."""
    d, h = n % 10, n % 100
    if d == 1 and h != 11:
        return one
    if 2 <= d <= 4 and not 12 <= h <= 14:
        return few
    return many
