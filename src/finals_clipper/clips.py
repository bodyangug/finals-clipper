"""Decides when to save a clip, merges multikills, and files the saved clips.

Timing (all on the monotonic clock):

* OBS saves the buffer as of the moment `save` is called, so a clip is saved
  `post_roll_s` after its latest event, to include what happened after the kill.
* Events that arrive while a clip is waiting extend it (a multikill becomes one clip),
  but only up to `max_extension_s` after its first event. Later events start a new clip.
* The replay buffer in OBS must therefore cover `pre_roll + max_extension_s + post_roll_s`.

Threading: `ClipManager` is not thread-safe. Recorder callbacks (e.g. obs-websocket events,
which arrive on another thread) must be handed to the main loop before calling
`on_replay_saved`.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Self

from finals_clipper.config import ScoringConfig
from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.planner import score_events

if TYPE_CHECKING:
    from collections.abc import Callable

    from finals_clipper.config import AppConfig, ClipConfig
    from finals_clipper.recorder import Recorder

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClipPolicy:
    post_roll_s: float
    max_extension_s: float
    # With a gap, a chain as when cutting a recording: an event joins the clip if it comes
    # less than merge_gap_s after the clip's previous one (and within max_extension_s of
    # its first, so the clip fits the buffer), and the clip waits merge_gap_s for one.
    merge_gap_s: float | None = None

    def __post_init__(self) -> None:
        if self.post_roll_s < 0 or self.max_extension_s < 0 or (self.merge_gap_s or 0) < 0:
            raise ValueError("post_roll_s, max_extension_s and merge_gap_s must not be negative")

    @classmethod
    def from_config(cls, cfg: ClipConfig) -> Self:
        return cls(post_roll_s=cfg.post_roll_s, max_extension_s=cfg.max_extension_s)


@dataclass(frozen=True, slots=True)
class ClipRequest:
    """One clip to save: the events it covers, in arrival order."""

    events: tuple[GameEvent, ...]

    def __post_init__(self) -> None:
        if not self.events:
            raise ValueError("a clip needs at least one event")

    @property
    def started_at(self) -> Timestamp:
        return self.events[0].at

    @property
    def counts(self) -> dict[EventType, int]:
        """Events per type, in `EventType` priority order."""
        counter = Counter(e.kind for e in self.events)
        return {kind: counter[kind] for kind in EventType if counter[kind]}

    @property
    def primary(self) -> EventType:
        """The type the clip is named after.

        Eliminations whenever there are any (a kill is the point of the clip, even among
        more assists); otherwise the most frequent type, ties broken by priority.
        """
        counts = self.counts
        if EventType.ELIMINATION in counts:
            return EventType.ELIMINATION
        return max(counts, key=lambda kind: (counts[kind], -list(EventType).index(kind)))


@dataclass(slots=True)
class _Pending:
    events: list[GameEvent] = field(default_factory=list)

    def accepts(self, event: GameEvent, policy: ClipPolicy) -> bool:
        within = event.at.mono <= self.events[0].at.mono + policy.max_extension_s
        if policy.merge_gap_s is None:
            return within
        return within and event.at.mono - self.events[-1].at.mono < policy.merge_gap_s

    def save_at(self, policy: ClipPolicy) -> float:
        # `accepts` keeps every event within max_extension_s of the first one,
        # so this is never later than first + max_extension_s + post_roll_s.
        last = self.events[-1].at.mono
        if policy.merge_gap_s is None:
            return last + policy.post_roll_s
        latest = self.events[0].at.mono + policy.max_extension_s + policy.post_roll_s
        return min(last + max(policy.post_roll_s, policy.merge_gap_s), latest)


class ClipScheduler:
    """Pure timing logic: which clips are due, given the events seen so far."""

    def __init__(self, policy: ClipPolicy) -> None:
        self._policy = policy
        self._pending: deque[_Pending] = deque()

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def last_mono(self) -> float | None:
        """When the newest waiting event happened (None: nothing waits)."""
        return self._pending[-1].events[-1].at.mono if self._pending else None

    def add(self, event: GameEvent) -> None:
        if self._pending and event.at.mono < self._pending[-1].events[-1].at.mono:
            raise ValueError("events must arrive in time order")
        if self._pending and self._pending[-1].accepts(event, self._policy):
            self._pending[-1].events.append(event)
        else:
            self._pending.append(_Pending([event]))

    def next_due(self) -> float | None:
        """Monotonic time at which the next clip should be saved, if any is waiting."""
        return self._pending[0].save_at(self._policy) if self._pending else None

    def pop_due(self, now: float) -> list[ClipRequest]:
        due: list[ClipRequest] = []
        while self._pending and self._pending[0].save_at(self._policy) <= now:
            due.append(ClipRequest(tuple(self._pending.popleft().events)))
        return due

    def pop_all(self) -> list[ClipRequest]:
        """Everything still waiting, e.g. when the game exits and the buffer is about to stop."""
        due = [ClipRequest(tuple(p.events)) for p in self._pending]
        self._pending.clear()
        return due


def clip_relative_path(request: ClipRequest, template: str, suffix: str, score: int = 0) -> Path:
    """`<date>/<rendered template><suffix>`, e.g. `2026-12-11/16-20-05_elim-x3.mp4`."""
    wall = request.started_at.wall
    counts = request.counts
    primary = request.primary
    name = template.format(
        date=wall.strftime("%Y-%m-%d"),
        time=wall.strftime("%H-%M-%S"),
        event=primary.label,
        count=counts[primary],
        events="+".join(f"{kind.label}-x{n}" for kind, n in counts.items()),
        score=score,
    )
    return Path(wall.strftime("%Y-%m-%d")) / f"{name}{suffix}"


def move_clip(
    src: Path,
    dest: Path,
    *,
    attempts: int = 5,
    delay_s: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Move `src` to `dest`, creating folders and never overwriting an existing clip.

    If `dest` exists, `-2`, `-3`, ... is appended to the name. A file that is still locked
    (OBS may hold it for a moment after reporting it saved) is retried a few times.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = free_name(dest)
    for attempt in range(1, attempts + 1):
        try:
            return Path(shutil.move(src, target))
        except PermissionError:
            if attempt == attempts:
                raise
            log.debug("clip %s is locked, retry %d/%d", src, attempt, attempts)
            sleep(delay_s)
        except OSError:
            # Another drive filling up mid-copy: the source is still whole; no half copy.
            if src.exists():
                with contextlib.suppress(OSError):
                    target.unlink(missing_ok=True)
            raise
    raise AssertionError("unreachable")


def free_name(dest: Path) -> Path:
    """`dest`, or `dest` with `-2`, `-3`, ... added to the name if that file exists."""
    if not dest.exists():
        return dest
    n = 2
    while (candidate := dest.with_name(f"{dest.stem}-{n}{dest.suffix}")).exists():
        n += 1
    return candidate


class ClipManager:
    """Glue between events, the recorder and the clip folder."""

    def __init__(
        self,
        recorder: Recorder,
        policy: ClipPolicy,
        output_dir: Path,
        filename_template: str,
        mover: Callable[[Path, Path], Path] = move_clip,
        scoring: ScoringConfig | None = None,
    ) -> None:
        self._recorder = recorder
        self._scheduler = ClipScheduler(policy)
        self._output_dir = output_dir
        self._template = filename_template
        self._mover = mover
        self._scoring = scoring or ScoringConfig()
        self._awaiting_file: deque[ClipRequest] = deque()

    @classmethod
    def from_config(cls, recorder: Recorder, cfg: AppConfig) -> Self:
        clip = cfg.clip
        return cls(
            recorder,
            ClipPolicy.from_config(clip),
            clip.output_dir,
            clip.filename,
            scoring=cfg.scoring,
        )

    @property
    def pending_count(self) -> int:
        """Clips waiting for their save time."""
        return self._scheduler.pending_count

    @property
    def awaiting_file_count(self) -> int:
        """Clips already requested from the recorder whose file has not arrived yet."""
        return len(self._awaiting_file)

    def next_due(self) -> float | None:
        return self._scheduler.next_due()

    def on_event(self, event: GameEvent) -> None:
        self._scheduler.add(event)

    def tick(self, now: float) -> list[ClipRequest]:
        """Ask the recorder to save every clip that is due; return those clips."""
        return self._request(self._scheduler.pop_due(now))

    def flush(self) -> list[ClipRequest]:
        """Save everything still waiting right now (game exit, shutdown)."""
        return self._request(self._scheduler.pop_all())

    def on_replay_saved(self, path: Path) -> Path | None:
        """File the clip the recorder just wrote. Returns its final path.

        Files arrive in the order the saves were requested. A file nobody asked for
        (e.g. a save triggered by hand in OBS) is left where it is, and None is returned.
        """
        if not self._awaiting_file:
            log.info("replay %s was not requested by the clipper; leaving it in place", path)
            return None
        request = self._awaiting_file.popleft()
        score = score_events(request.events, self._scoring)
        dest = self._output_dir / clip_relative_path(request, self._template, path.suffix, score)
        final = self._mover(path, dest)
        log.info("saved clip %s", final)
        return final

    def _request(self, requests: list[ClipRequest]) -> list[ClipRequest]:
        for request in requests:
            self._recorder.save()
            self._awaiting_file.append(request)
        return requests
