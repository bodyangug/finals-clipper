from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

import pytest

from finals_clipper.events import EventType, GameEvent, Timestamp

# 2026-12-11 16:20:05 local time, so the expected clip names are easy to read in tests.
BASE_WALL = datetime(2026, 12, 11, 16, 20, 5)

MakeTs = Callable[[float], Timestamp]
MakeEvent = Callable[..., GameEvent]


def ts(seconds: float) -> Timestamp:
    """A timestamp `seconds` after the test epoch, on both clocks."""
    return Timestamp(mono=1000.0 + seconds, wall=BASE_WALL + timedelta(seconds=seconds))


@pytest.fixture
def make_ts() -> MakeTs:
    return ts


@pytest.fixture
def make_event() -> MakeEvent:
    def factory(
        seconds: float, kind: EventType = EventType.ELIMINATION, confidence: float = 0.9
    ) -> GameEvent:
        return GameEvent(kind=kind, at=ts(seconds), confidence=confidence)

    return factory
