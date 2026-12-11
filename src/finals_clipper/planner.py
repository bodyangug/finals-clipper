"""Groups events into clips and works out which part of the video each clip covers.

Shared by every place that cuts video: review segments now, session clips and trimmed
replays later. Times are seconds in the source video (`GameEvent.at.mono`).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from finals_clipper.events import EventType, GameEvent

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


@dataclass(frozen=True, slots=True)
class Window:
    """How much video to keep before and after an event of a given type."""

    pre_roll_s: float
    post_roll_s: float

    def __post_init__(self) -> None:
        if self.pre_roll_s < 0 or self.post_roll_s < 0:
            raise ValueError("pre_roll_s and post_roll_s must not be negative")


@dataclass(frozen=True, slots=True)
class PlannedClip:
    events: tuple[GameEvent, ...]
    start_s: float
    end_s: float

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s

    @property
    def counts(self) -> dict[EventType, int]:
        counter = Counter(e.kind for e in self.events)
        return {kind: counter[kind] for kind in EventType if counter[kind]}


def plan_clips(
    events: Sequence[GameEvent],
    *,
    max_extension_s: float,
    default_window: Window,
    windows: Mapping[EventType, Window] | None = None,
    bounds: tuple[float, float] | None = None,
) -> list[PlannedClip]:
    """Merge events into clips and compute each clip's `[start, end]`.

    * An event joins the current clip if it happens at most `max_extension_s` after the
      clip's first event (a multikill becomes one clip); otherwise it starts a new clip.
    * A clip spans from the earliest `event - pre_roll` to the latest `event + post_roll`,
      using each event type's window, clamped to `bounds` (usually `(0, video duration)`).
    """
    if max_extension_s < 0:
        raise ValueError("max_extension_s must not be negative")
    if bounds is not None and bounds[1] <= bounds[0]:
        raise ValueError(f"bad bounds {bounds}")
    per_kind = windows or {}

    groups: list[list[GameEvent]] = []
    for event in sorted(events, key=lambda e: e.at.mono):
        if groups and event.at.mono <= groups[-1][0].at.mono + max_extension_s:
            groups[-1].append(event)
        else:
            groups.append([event])

    clips: list[PlannedClip] = []
    for group in groups:
        start = min(e.at.mono - per_kind.get(e.kind, default_window).pre_roll_s for e in group)
        end = max(e.at.mono + per_kind.get(e.kind, default_window).post_roll_s for e in group)
        if bounds is not None:
            start = max(start, bounds[0])
            end = min(end, bounds[1])
        if end > start:
            clips.append(PlannedClip(tuple(group), start, end))
    return clips
