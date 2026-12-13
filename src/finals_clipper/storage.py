"""Room on the recording drive: old session recordings are deleted once they have served.

A session recording takes ~1 GB a minute at 1440p. Once it is scanned and its clips are cut,
the recording itself is only needed to review it. So a recording is deleted when it is

* scanned (it has a review scan: session mode leaves one, the recordings page makes one),
* not reviewed: no answer and no added mark in any of its reviews (a reviewed recording is
  labelled data, and stays until it is deleted by hand), and
* older than `storage.keep_days`, or, with `storage.max_gb`, among the oldest such
  recordings while all of them together take more than that.

A recording that was never scanned is never deleted: its clips may not be cut yet. Nor is
one still being written. Its review folders go with it: without the video nothing can be
done with them.
"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from finals_clipper.review.store import SESSION_FILE, ReviewSession, review_dir_for

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from finals_clipper.events import EventType

GB = 1024**3
FRESH_S = 3600.0  # a recording changed within this long may still be written: left alone
VIDEO_SUFFIXES = (".mkv", ".mp4")  # what OBS writes and the browser plays


@dataclass(frozen=True, slots=True)
class Recording:
    path: Path
    size: int
    modified: datetime
    scanned: bool
    reviewed: bool

    @property
    def deletable(self) -> bool:
        return self.scanned and not self.reviewed


def review_state(video: Path, kinds: Iterable[EventType]) -> tuple[bool, bool]:
    """`(scanned, reviewed)`: a review scan exists; any answer or added mark in one."""
    scanned = reviewed = False
    for kind in kinds:
        file = review_dir_for(video, kind) / SESSION_FILE
        if not file.exists():
            continue
        scanned = True
        try:
            session = ReviewSession.load(file)
        except ValueError:
            return True, True  # unreadable: keep it, a person has to look
        if session.reviewed_count or session.missed:
            reviewed = True
    return scanned, reviewed


def find_recordings(dirs: Sequence[Path], kinds: Sequence[EventType]) -> list[Recording]:
    """Videos directly inside the folders, oldest first."""
    found: list[Recording] = []
    for folder in dirs:
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            if p.suffix.lower() not in VIDEO_SUFFIXES or not p.is_file() or ".repairing" in p.name:
                continue
            st = p.stat()
            scanned, reviewed = review_state(p, kinds)
            found.append(
                Recording(p, st.st_size, datetime.fromtimestamp(st.st_mtime), scanned, reviewed)
            )
    return sorted(found, key=lambda r: r.modified)


def delete_at(recording: Recording, keep_days: float) -> datetime | None:
    """When the age rule deletes this recording; None if it never does."""
    if keep_days <= 0 or not recording.deletable:
        return None
    return recording.modified + timedelta(days=keep_days)


def due(
    recordings: Sequence[Recording], *, keep_days: float, max_bytes: int, now: datetime
) -> list[Recording]:
    """The recordings to delete now: past `keep_days`, then the oldest over `max_bytes`."""
    fresh = now - timedelta(seconds=FRESH_S)
    chosen: list[Recording] = []
    left: list[Recording] = []
    for r in recordings:
        when = delete_at(r, keep_days)
        if r.modified > fresh or not r.deletable:
            left.append(r)
        elif when is not None and when <= now:
            chosen.append(r)
        else:
            left.append(r)
    if max_bytes > 0:
        total = sum(r.size for r in left)
        for r in left:  # oldest first
            if total <= max_bytes:
                break
            if r.deletable and r.modified <= fresh:
                chosen.append(r)
                total -= r.size
    return chosen


def delete_recording(video: Path, kinds: Iterable[EventType], *, keep_reviews: bool) -> None:
    """Delete the video, and its review folders unless `keep_reviews` (labelled data)."""
    video.unlink()
    if keep_reviews:
        return
    for kind in kinds:
        folder = review_dir_for(video, kind)
        if folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)


def prune_recordings(
    dirs: Sequence[Path],
    kinds: Sequence[EventType],
    *,
    keep_days: float,
    max_gb: float,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[Recording]:
    """Delete the recordings `due` now; returns them. A file in use is skipped."""
    if keep_days <= 0 and max_gb <= 0:
        return []
    when = now or datetime.fromtimestamp(time.time())
    removed: list[Recording] = []
    for r in due(
        find_recordings(dirs, kinds), keep_days=keep_days, max_bytes=round(max_gb * GB), now=when
    ):
        if not dry_run:
            try:
                delete_recording(r.path, kinds, keep_reviews=False)
            except OSError:
                continue  # open in a player: next time
        removed.append(r)
    return removed
