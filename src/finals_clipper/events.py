"""Core value types shared by detection, the event engine and clip management."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime


class EventType(StrEnum):
    """Kinds of in-game events the clipper can react to.

    Declaration order doubles as priority: when one clip mixes several kinds,
    the earlier kind wins ties when choosing the clip's name.
    """

    ELIMINATION = "elimination"
    ASSIST = "assist"
    REVIVE = "revive"  # the player revived a teammate
    DEATH = "death"
    ROUND_WIN = "round_win"
    CASHOUT = "cashout"
    MANUAL = "manual"  # the player saved the moment with the hotkey (OBS's "save replay")

    @property
    def label(self) -> str:
        """Short name used in clip file names."""
        return _LABELS[self]


_LABELS: dict[EventType, str] = {
    EventType.ELIMINATION: "elim",
    EventType.ASSIST: "assist",
    EventType.REVIVE: "revive",
    EventType.DEATH: "death",
    EventType.ROUND_WIN: "roundwin",
    EventType.CASHOUT: "cashout",
    EventType.MANUAL: "manual",
}


@dataclass(frozen=True, slots=True)
class Timestamp:
    """A moment read from both clocks.

    `mono` (seconds, from `time.monotonic`) drives every timer, because it never
    jumps. `wall` is only used for human-facing things such as file names.
    """

    mono: float
    wall: datetime


@dataclass(frozen=True, slots=True)
class GameEvent:
    """A confirmed in-game event.

    `at` is when the event first appeared on screen (the first frame of the
    detection streak), not when it was confirmed.
    """

    kind: EventType
    at: Timestamp
    confidence: float
