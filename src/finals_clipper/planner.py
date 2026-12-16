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
    from collections.abc import Iterable, Mapping, Sequence

    from finals_clipper.config import ScoringConfig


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


# Points of kinds a config's [scoring.points] may not name: a moment saved by hand ranks with
# a double kill, above what the detector finds alone.
FALLBACK_POINTS = {EventType.MANUAL: 30.0}


def score_events(events: Iterable[GameEvent], scoring: ScoringConfig) -> int:
    """Points for every event, plus a bonus that grows with the eliminations in the clip."""
    counts = Counter(e.kind for e in events)
    total = sum(
        scoring.points.get(kind, FALLBACK_POINTS.get(kind, 0.0)) * n for kind, n in counts.items()
    )
    kills = counts[EventType.ELIMINATION]
    if kills:
        bonus = scoring.multikill_bonus
        total += bonus[min(kills, len(bonus)) - 1]
    return round(total)


def plan_clips(
    events: Sequence[GameEvent],
    *,
    max_extension_s: float,
    default_window: Window,
    windows: Mapping[EventType, Window] | None = None,
    bounds: tuple[float, float] | None = None,
    merge_overlaps: bool = False,
    merge_gap_s: float | None = None,
) -> list[PlannedClip]:
    """Merge events into clips and compute each clip's `[start, end]`.

    * An event joins the current clip if it happens at most `max_extension_s` after the
      clip's first event (a multikill becomes one clip); otherwise it starts a new clip.
    * With `merge_gap_s`, a chain instead: an event joins the clip if it comes less than
      `merge_gap_s` after the clip's previous event, however long the clip gets. Kills at
      0, 10 and 24 s with a 15 s gap are one clip.
    * A clip spans from the earliest `event - pre_roll` to the latest `event + post_roll`,
      using each event type's window, clamped to `bounds` (usually `(0, video duration)`).
    * With `merge_overlaps`, clips that overlap or touch become one, however long: cutting
      a finished recording has no buffer to fit, and two clips would repeat the same video.
      The live mode keeps the `max_extension_s` limit, which its replay buffer needs.
    """
    if max_extension_s < 0 or (merge_gap_s is not None and merge_gap_s < 0):
        raise ValueError("max_extension_s and merge_gap_s must not be negative")
    if bounds is not None and bounds[1] <= bounds[0]:
        raise ValueError(f"bad bounds {bounds}")
    per_kind = windows or {}

    groups: list[list[GameEvent]] = []
    for event in sorted(events, key=lambda e: e.at.mono):
        if groups and (
            event.at.mono - groups[-1][-1].at.mono < merge_gap_s
            if merge_gap_s is not None
            else event.at.mono <= groups[-1][0].at.mono + max_extension_s
        ):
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
        if end <= start:
            continue
        if merge_overlaps and clips and start <= clips[-1].end_s:
            last = clips[-1]
            clips[-1] = PlannedClip(
                last.events + tuple(group), min(last.start_s, start), max(last.end_s, end)
            )
        else:
            clips.append(PlannedClip(tuple(group), start, end))
    return clips
