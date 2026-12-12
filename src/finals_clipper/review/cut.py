"""Clips from a reviewed recording: cut by the human answers, not by the raw detector.

Per moment (candidate) of every scanned kind:

* "confirmed" (Y): the events as found;
* a corrected count: that many events. Fewer than found keeps the surest ones not seen
  while the death bar was up; more than found adds the rest at the moment's last event;
* "rejected" (N) with no count, or a count of 0, and "spectating" (S): nothing;
* every missed mark (M / A) is an event of its own.

The events are then planned and cut exactly as `process` does (windows, merging, score,
sidecar, no re-encoding). Cutting again does not repeat a clip: a clip of the same moment
is kept if it holds the same events, and replaced if the answers changed its count.
Events added by a person (missed marks, a raised count) get confidence 1.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.media import cut_copy, probe
from finals_clipper.process import cut_planned, plan, recording_start
from finals_clipper.review.store import (
    SESSION_FILE,
    Candidate,
    ReviewSession,
    Verdict,
    answer_count,
    review_dir_for,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from finals_clipper.config import AppConfig
    from finals_clipper.process import ClipResult

HUMAN_CONFIDENCE = 1.0


class NotReviewedError(ValueError):
    """The recording is not scanned, or some of its moments have no answer yet."""


def answered(candidate: Candidate) -> bool:
    return candidate.verdict is not None or candidate.kills is not None


def load_reviewed(video: Path, config: AppConfig) -> dict[EventType, ReviewSession]:
    """Every scanned kind's review of the recording; NotReviewedError unless all answered."""
    sessions: dict[EventType, ReviewSession] = {}
    for kind in config.detection:
        file = review_dir_for(video, kind) / SESSION_FILE
        if file.exists():
            sessions[kind] = ReviewSession.load(file)
    if not sessions:
        raise NotReviewedError("the recording is not scanned yet")
    open_ = sum(1 for s in sessions.values() for c in s.candidates if not answered(c))
    if open_:
        raise NotReviewedError(f"{open_} moment(s) are not reviewed yet")
    return sessions


def candidate_times(candidate: Candidate) -> list[tuple[float, float]]:
    """`(time, confidence)` of the events a reviewed moment really holds."""
    if candidate.verdict is Verdict.SPECTATING:
        return []
    real = answer_count(candidate) or 0
    if real <= 0 or not candidate.events:
        return []
    # Surest first, popups seen while dead last: those were most likely a teammate's.
    ranked = sorted(candidate.events, key=lambda e: (e.dead, -e.confidence, e.t))
    kept = [(e.t, e.confidence) for e in ranked[:real]]
    last = max(e.t for e in candidate.events)
    kept += [(last, HUMAN_CONFIDENCE)] * (real - len(kept))
    return sorted(kept)


def reviewed_events(
    sessions: Mapping[EventType, ReviewSession], recorded_at: datetime
) -> list[GameEvent]:
    """The events the answers say happened, in time order."""

    def event(kind: EventType, t: float, confidence: float) -> GameEvent:
        return GameEvent(kind, Timestamp(t, recorded_at + timedelta(seconds=t)), confidence)

    events: list[GameEvent] = []
    for kind, session in sessions.items():
        for c in session.candidates:
            events += [event(kind, t, conf) for t, conf in candidate_times(c)]
        events += [event(m.kind, m.t, HUMAN_CONFIDENCE) for m in session.missed]
    order = list(EventType)
    return sorted(events, key=lambda e: (e.at.mono, order.index(e.kind)))


def cut_reviewed(
    video: Path,
    config: AppConfig,
    *,
    output_dir: Path | None = None,
    progress: Callable[[str, float, float], None] | None = None,
    now: Callable[[], datetime] = datetime.now,
    cutter: Callable[[Path, Path, float, float], float] = cut_copy,
) -> list[ClipResult]:
    """Cut the reviewed recording's clips into the clip folder; see the module docstring."""
    video = video.resolve()
    sessions = load_reviewed(video, config)
    duration = probe(video).duration_s or max(s.video.duration_s for s in sessions.values())
    recorded_at = recording_start(video, duration)
    planned = plan(reviewed_events(sessions, recorded_at), config, duration)
    if progress is not None:
        progress("cut", 0, len(planned))
    return cut_planned(
        video,
        planned,
        config,
        output_dir or config.clip.output_dir,
        recorded_at,
        replace=True,
        now=now,
        cutter=cutter,
        progress=progress,
    )
