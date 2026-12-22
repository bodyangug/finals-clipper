"""Decides when to save a clip, chains events into one, and names and files the clips.

Timing (all on the monotonic clock):

* An event joins the waiting clip if it comes less than `merge_gap_s` after the clip's
  previous one, and within `max_chain_s` of its first; else it starts a new clip.
* A clip is due once nothing can join it any more and its post roll is filmed.
* The buffer must therefore cover `pre_roll + max_chain_s + post_roll_s`.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from finals_clipper.events import EventType, GameEvent, Timestamp

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClipPolicy:
    post_roll_s: float
    max_chain_s: float
    merge_gap_s: float

    def __post_init__(self) -> None:
        if min(self.post_roll_s, self.max_chain_s, self.merge_gap_s) < 0:
            raise ValueError("post_roll_s, max_chain_s and merge_gap_s must not be negative")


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
        return (
            event.at.mono <= self.events[0].at.mono + policy.max_chain_s
            and event.at.mono - self.events[-1].at.mono < policy.merge_gap_s
        )

    def save_at(self, policy: ClipPolicy) -> float:
        latest = self.events[0].at.mono + policy.max_chain_s + policy.post_roll_s
        waited = self.events[-1].at.mono + max(policy.post_roll_s, policy.merge_gap_s)
        return min(waited, latest)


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

    def pop_due(self, now: float) -> list[ClipRequest]:
        due: list[ClipRequest] = []
        while self._pending and self._pending[0].save_at(self._policy) <= now:
            due.append(ClipRequest(tuple(self._pending.popleft().events)))
        return due

    def pop_all(self) -> list[ClipRequest]:
        """Everything still waiting, when the match ends."""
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
    (a player, a virus scan) is retried a few times.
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
