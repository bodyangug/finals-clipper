"""Which game keys and mouse buttons are held, for the key overlay on a clip.

Off unless `[clip] keys = true`. While a match is on and the game is in front, the app asks
Windows `KEY_POLL_HZ` times a second whether each key of the overlay is down
(GetAsyncKeyState): no hook, nothing in the game, no other key. The changes stay in memory
for `KEEP_S`; a saved clip takes its own stretch of them into its sidecar, and nothing else
is kept anywhere.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from datetime import datetime

log = logging.getLogger(__name__)

KEY_POLL_HZ = 60
# The clips of a match are cut after it ([session] cut_after_match): the keys of its first
# minutes are needed then. A few changes a second: an hour is a few hundred kB.
KEEP_S = 3600.0


@dataclass(frozen=True, slots=True)
class Key:
    name: str  # what the overlay prints, and the id in a sidecar
    vk: int  # Windows virtual-key code
    width: float = 1.0  # in key units, for the overlay


# The overlay's keyboard, row by row: the left of a keyboard, where a shooter's keys are.
ROWS: tuple[tuple[Key, ...], ...] = (
    (Key("~", 0xC0), Key("1", 0x31), Key("2", 0x32), Key("3", 0x33), Key("4", 0x34),
     Key("5", 0x35)),
    (Key("Tab", 0x09, 1.5), Key("Q", 0x51), Key("W", 0x57), Key("E", 0x45), Key("R", 0x52),
     Key("T", 0x54)),
    (Key("Caps", 0x14, 1.75), Key("A", 0x41), Key("S", 0x53), Key("D", 0x44), Key("F", 0x46),
     Key("G", 0x47)),
    (Key("Shift", 0x10, 2.0), Key("Z", 0x5A), Key("X", 0x58), Key("C", 0x43), Key("V", 0x56),
     Key("B", 0x42)),
    (Key("Ctrl", 0x11, 1.5), Key("Alt", 0x12, 1.5), Key("Space", 0x20, 4.25)),
)  # fmt: skip
MOUSE: tuple[Key, ...] = (
    Key("LMB", 0x01), Key("RMB", 0x02), Key("MMB", 0x04), Key("M4", 0x05), Key("M5", 0x06),
)  # fmt: skip
ALL_KEYS: tuple[Key, ...] = (*(k for row in ROWS for k in row), *MOUSE)

Change = tuple[float, str, bool]  # (seconds from the clip's start, key name, down)


def _read_keys(keys: Sequence[Key]) -> set[str]:
    """The keys held now (Windows)."""
    import ctypes

    state = ctypes.windll.user32.GetAsyncKeyState
    return {k.name for k in keys if state(k.vk) & 0x8000}


def game_in_front(names: Iterable[str]) -> Callable[[], bool]:
    """True while the foreground window belongs to one of the game's processes."""
    wanted = {n.lower() for n in names}
    cache: dict[int, str] = {}

    def check() -> bool:
        import ctypes
        from ctypes import wintypes

        import psutil

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in cache:
            if len(cache) > 64:
                cache.clear()
            try:
                cache[pid.value] = psutil.Process(pid.value).name().lower()
            except psutil.Error:
                return False
        return cache[pid.value] in wanted

    return check


class InputRecorder:
    """Key changes of the last `keep_s`, recorded between `start` and `stop`."""

    def __init__(
        self,
        in_front: Callable[[], bool],
        *,
        keys: Sequence[Key] = ALL_KEYS,
        read: Callable[[Sequence[Key]], set[str]] = _read_keys,
        clock: Callable[[], float] = time.time,
        keep_s: float = KEEP_S,
        background: bool = True,  # poll on a thread of its own (tests poll by hand)
    ) -> None:
        self._background = background
        self._in_front, self._keys, self._read, self._clock = in_front, keys, read, clock
        self._keep_s = keep_s
        self._changes: deque[tuple[float, str, bool]] = deque()  # (wall time, key, down)
        self._held: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @classmethod
    def for_game(cls, process_names: Iterable[str]) -> InputRecorder | None:
        if sys.platform != "win32":
            return None
        return cls(game_in_front(process_names))

    def start(self) -> None:
        """A match began: record (from nothing held)."""
        with self._lock:
            self._changes.clear()
            self._held = set()
        if not self._background or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="input-log", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """The match ended: stop asking Windows (what is recorded stays until `start`)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self.poll(held=set())  # everything let go at the end

    def _run(self) -> None:
        while not self._stop.wait(1 / KEY_POLL_HZ):
            try:
                self.poll()
            except Exception:  # never stop the match for the overlay
                log.exception("input log: could not read the keys")
                self._stop.wait(1.0)

    def poll(self, held: set[str] | None = None) -> None:
        """Note what changed since the last look (nothing is held while the game is not in
        front: typing elsewhere is not the game's)."""
        if held is None:
            held = self._read(self._keys) if self._in_front() else set()
        now = self._clock()
        with self._lock:
            for name in sorted(held - self._held):
                self._changes.append((now, name, True))
            for name in sorted(self._held - held):
                self._changes.append((now, name, False))
            self._held = held
            while self._changes and self._changes[0][0] < now - self._keep_s:
                self._changes.popleft()

    def between(self, start: datetime, end: datetime) -> list[Change]:
        """The changes from `start` to `end`, in seconds from `start`; the keys already
        held at `start` come first, as pressed at 0."""
        t0, t1 = start.timestamp(), end.timestamp()
        held: set[str] = set()
        inside: list[Change] = []
        with self._lock:
            changes = list(self._changes)
        for at, name, down in changes:
            if at < t0:
                (held.add if down else held.discard)(name)
            elif at <= t1:
                inside.append((round(at - t0, 3), name, down))
        return [(0.0, name, True) for name in sorted(held)] + inside


def held_at(changes: Sequence[Change], t: float) -> frozenset[str]:
    """The keys held at `t` seconds into the clip."""
    held: set[str] = set()
    for at, name, down in changes:
        if at > t:
            break
        (held.add if down else held.discard)(name)
    return frozenset(held)
