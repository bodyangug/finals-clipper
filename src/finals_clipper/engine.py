"""Turns per-frame detector scores into discrete game events.

Rules, applied independently per event type:

* An event fires once the score stays at or above `threshold` for
  `consecutive_frames` frames in a row. Shorter spikes (explosions, flashes) are ignored.
* After firing, the type is disarmed until the score drops below the threshold again
  (rising edge), so a popup that stays on screen produces a single event.
* A new streak that completes within `cooldown_s` of the previous event is treated as the
  same popup flickering: it is swallowed and does not fire later either.
* A pause between frames longer than `max_frame_gap_s` (alt-tab, paused capture) breaks
  any streak, because the frames around the gap are not really consecutive.

The engine is a pure state machine: time comes in with every frame, which keeps it
deterministic and easy to test.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from finals_clipper.events import EventType, GameEvent, Timestamp

if TYPE_CHECKING:
    from collections.abc import Mapping

    from finals_clipper.config import AppConfig, DetectionConfig


@dataclass(frozen=True, slots=True)
class EventRule:
    threshold: float
    consecutive_frames: int
    cooldown_s: float

    def __post_init__(self) -> None:
        if self.consecutive_frames < 1:
            raise ValueError("consecutive_frames must be at least 1")
        if self.cooldown_s < 0:
            raise ValueError("cooldown_s must not be negative")

    @classmethod
    def from_config(cls, cfg: DetectionConfig) -> Self:
        return cls(
            threshold=cfg.threshold,
            consecutive_frames=cfg.consecutive_frames,
            cooldown_s=cfg.cooldown_s,
        )


@dataclass(slots=True)
class _Track:
    streak: int = 0
    streak_start: Timestamp | None = None
    streak_peak: float = 0.0
    armed: bool = True
    last_fired_mono: float | None = None

    def break_streak(self) -> None:
        self.streak = 0
        self.streak_start = None
        self.streak_peak = 0.0


class EventEngine:
    def __init__(self, rules: Mapping[EventType, EventRule], max_frame_gap_s: float = 0.5) -> None:
        if max_frame_gap_s <= 0:
            raise ValueError("max_frame_gap_s must be positive")
        self._rules = dict(rules)
        self._max_gap = max_frame_gap_s
        self._tracks = {kind: _Track() for kind in self._rules}
        self._last_mono: float | None = None

    @classmethod
    def from_config(cls, config: AppConfig) -> Self:
        return cls({kind: EventRule.from_config(cfg) for kind, cfg in config.detection.items()})

    @property
    def event_types(self) -> frozenset[EventType]:
        return frozenset(self._rules)

    def feed(self, at: Timestamp, scores: Mapping[EventType, float | None]) -> list[GameEvent]:
        """Process one frame.

        `scores` holds the detector confidence per event type for this frame. A missing
        type or `None` counts as "not detected". Types without a rule are ignored.
        Returns the events confirmed on this frame (usually none).
        """
        if self._last_mono is not None:
            gap = at.mono - self._last_mono
            if gap < 0:
                raise ValueError(f"frames must arrive in time order (went back {-gap:.3f} s)")
            if gap > self._max_gap:
                self._break_all_streaks()
        self._last_mono = at.mono

        fired: list[GameEvent] = []
        for kind, rule in self._rules.items():
            event = self._update(kind, rule, self._tracks[kind], at, scores.get(kind))
            if event is not None:
                fired.append(event)
        return fired

    def reset(self) -> None:
        """Forget all streaks and cooldowns, e.g. when detection is paused or a match ends."""
        self._tracks = {kind: _Track() for kind in self._rules}
        self._last_mono = None

    def _break_all_streaks(self) -> None:
        for track in self._tracks.values():
            track.break_streak()

    @staticmethod
    def _update(
        kind: EventType,
        rule: EventRule,
        track: _Track,
        at: Timestamp,
        score: float | None,
    ) -> GameEvent | None:
        if score is None or score < rule.threshold:
            track.break_streak()
            track.armed = True
            return None

        if track.streak == 0:
            track.streak_start = at
        track.streak += 1
        track.streak_peak = max(track.streak_peak, score)

        if not track.armed or track.streak < rule.consecutive_frames:
            return None

        track.armed = False
        in_cooldown = (
            track.last_fired_mono is not None and at.mono - track.last_fired_mono < rule.cooldown_s
        )
        if in_cooldown:
            return None

        track.last_fired_mono = at.mono
        start = track.streak_start
        assert start is not None  # set on the first frame of the streak
        return GameEvent(kind=kind, at=start, confidence=track.streak_peak)
