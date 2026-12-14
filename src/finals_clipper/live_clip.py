"""Live mode: clips saved from OBS's replay buffer while the match goes on.

No recording of the whole match. While a match is on, OBS keeps its replay buffer (the last
90 s, `RecRBTime` in the OBS profile) and the live detector watches the screen. Each own
event is handed here. Events join a clip as when cutting a recording (each less than
`merge_gap_s` after the previous one), but only within `live_chain_s` of its first event,
so the clip still fits the buffer. Once nothing can join any more (`merge_gap_s` after the
last event, or the extension is over and its post roll filmed), the buffer is
saved, and the clip window is cut out of the saved file without re-encoding, with the same
naming, score and sidecar JSON as clips cut from recordings. The saved buffer is deleted.

Times: an event carries the wall time of its popup's first frame. The saved file ends when
the save was asked for, so it starts `duration` before that; event times inside it follow.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from finals_clipper.clips import ClipPolicy, ClipScheduler, move_clip
from finals_clipper.events import GameEvent, Timestamp
from finals_clipper.media import MediaError, cut_copy, probe
from finals_clipper.planner import score_events
from finals_clipper.process import cut_clip, plan

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from finals_clipper.clips import ClipRequest
    from finals_clipper.config import AppConfig
    from finals_clipper.media import VideoInfo

log = logging.getLogger(__name__)

TICK_S = 0.25


class ReplaySaver(Protocol):
    def save_replay(self) -> Path:
        """Save the replay buffer; returns the file once it is written. ObsError if not."""
        ...


@dataclass(slots=True)
class SavedClip:
    at: str  # wall time, HH:MM:SS
    events: int
    clips: list[str] = field(default_factory=list)
    error: str | None = None


def post_roll(config: AppConfig) -> float:
    """The longest video kept after an event, over every kind."""
    clip = config.clip
    return max([clip.post_roll_s, *(w.post_roll_s for w in clip.window.values())])


class LiveClipper:
    """Own events in, clips out, while `arm`ed (a match is on and the buffer runs)."""

    def __init__(
        self,
        config: AppConfig,
        saver: ReplaySaver,
        *,
        output_dir: Path | None = None,
        dry_run: bool = False,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = datetime.now,
        prober: Callable[[Path], VideoInfo] = probe,
        cutter: Callable[[Path, Path, float, float], float] = cut_copy,
        background: bool = True,
        on_saved: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self._saver = saver
        self._out = output_dir or config.clip.output_dir
        self.dry_run = dry_run
        self._clock, self._now = clock, now
        self._prober, self._cutter = prober, cutter
        self._policy = ClipPolicy(
            post_roll(config), config.clip.live_chain_s, config.clip.merge_gap_s
        )
        self._scheduler = ClipScheduler(self._policy)
        self._lock = threading.Lock()  # the scheduler and the history
        self._saving = threading.Lock()  # one save at a time, in order
        self._armed = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._background = background  # tick on a thread of its own (tests tick by hand)
        self.history: list[SavedClip] = []  # newest last
        self._on_saved = on_saved  # after each save that made clips (the chime)

    # --- the match ------------------------------------------------------------------------

    def arm(self) -> None:
        """A match began and the buffer runs: take events and save clips."""
        with self._lock:
            if self._armed:
                return
            self._armed = True
            self._scheduler = ClipScheduler(self._policy)
        self._stop.clear()
        if self._background:
            self._thread = threading.Thread(target=self._run, name="live-clipper", daemon=True)
            self._thread.start()

    def disarm(self, *, flush: bool = True) -> None:
        """The match ended: save what still waits (while the buffer still runs), then stop.

        `flush=False` drops it instead (the buffer is gone, OBS stopped).
        """
        with self._lock:
            if not self._armed:
                return
            self._armed = False
            waiting = self._scheduler.pop_all()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)
            self._thread = None
        if flush:
            for request in waiting:
                self._save(request)
        elif waiting:
            log.warning("buffer gone: %d clips not saved", len(waiting))

    @property
    def armed(self) -> bool:
        return self._armed

    def on_event(self, event: GameEvent) -> None:
        """An own event from the detector (any thread). Ignored while not armed."""
        lag = (self._now() - event.at.wall).total_seconds()
        stamped = GameEvent(
            kind=event.kind,
            at=Timestamp(mono=self._clock() - max(0.0, lag), wall=event.at.wall),
            confidence=event.confidence,
        )
        with self._lock:
            if not self._armed:
                return
            try:
                self._scheduler.add(stamped)
            except ValueError:  # out of order by a hair: it still belongs to the last clip
                log.debug("event out of order, dropped: %s", event)

    # --- saving ---------------------------------------------------------------------------

    def tick(self) -> None:
        with self._lock:
            due = self._scheduler.pop_due(self._clock()) if self._armed else []
        for request in due:
            self._save(request)

    def _run(self) -> None:
        while not self._stop.wait(TICK_S):
            try:
                self.tick()
            except Exception:  # the loop must outlive one bad save
                log.exception("live clip failed")

    def _save(self, request: ClipRequest) -> None:
        with self._saving:
            entry = SavedClip(self._now().strftime("%H:%M:%S"), len(request.events))
            try:
                if self.dry_run:
                    log.info("dry run: would save a clip of %s", _describe(request.events))
                else:
                    entry.clips = self._cut(request)
                    if entry.clips and self._on_saved is not None:
                        self._on_saved()
            except Exception as exc:  # reported on the page; the next clip may work
                log.exception("could not save a live clip")
                entry.error = str(exc)
            with self._lock:
                self.history = [*self.history[-49:], entry]

    def _cut(self, request: ClipRequest) -> list[str]:
        asked = self._now()
        replay = self._saver.save_replay()
        info = self._prober(replay)
        starts = asked - timedelta(seconds=info.duration_s)
        events = [
            GameEvent(
                kind=e.kind,
                at=Timestamp(mono=(e.at.wall - starts).total_seconds(), wall=e.at.wall),
                confidence=e.confidence,
            )
            for e in request.events
        ]
        if events[0].at.mono < 0:
            log.warning(
                "the buffer is shorter than the clip: it starts %.1f s late", -events[0].at.mono
            )
        made: list[str] = []
        try:
            for clip in plan(events, self.config, info.duration_s):
                score = score_events(clip.events, self.config.scoring)
                final, _ = cut_clip(
                    replay, clip, score, self.config, self._out, starts, self._now(),
                    cutter=self._cutter,
                )  # fmt: skip
                made.append(final.name)
                log.info("live clip %s (%s)", final, _describe(clip.events))
        except MediaError:
            if made:
                raise
            # Cutting failed: keep the whole saved buffer as the clip rather than nothing.
            dest = self._out / starts.strftime("%Y-%m-%d") / replay.name
            final = move_clip(replay, dest)
            log.warning("could not cut the replay; kept it whole as %s", final)
            return [final.name]
        replay.unlink(missing_ok=True)
        return made

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "armed": self._armed,
                "dry_run": self.dry_run,
                "waiting": self._scheduler.pending_count if self._armed else 0,
                "saved": [
                    {"at": s.at, "events": s.events, "clips": s.clips, "error": s.error}
                    for s in self.history[-10:]
                ],
                "clips": sum(len(s.clips) for s in self.history),
            }


def _describe(events: tuple[GameEvent, ...] | list[GameEvent]) -> str:
    return ", ".join(f"{e.kind.value} {e.at.wall:%H:%M:%S}" for e in events)
