"""Session mode, offline: a recording in, scored clips out.

`process_recording` decodes the recording once, scores every event type on its own part of
the frame, turns the score tracks into events, groups them into clips, cuts each clip
without re-encoding and writes a sidecar JSON next to it. `prune` applies the retention
rule (low-scoring clips are deleted after a few days).
"""

from __future__ import annotations

import os
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from dataclasses import replace as with_changes
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from finals_clipper.clips import ClipRequest, clip_relative_path, free_name
from finals_clipper.detectors.player_state import DeathBar
from finals_clipper.detectors.score_row import ScoreRow
from finals_clipper.detectors.template import TemplateDetector, detector_for
from finals_clipper.engine import EventRule
from finals_clipper.events import EventType, GameEvent
from finals_clipper.media import (
    GrayFrame,
    MediaError,
    PixelRegion,
    cut_copy,
    probe,
    read_region_at,
    read_roi_frames,
)
from finals_clipper.planner import PlannedClip, Window, plan_clips, score_events
from finals_clipper.review.scan import find_events

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from concurrent.futures import Future

    from numpy.typing import NDArray

    from finals_clipper.config import AppConfig
    from finals_clipper.media import VideoInfo

SIDECAR_VERSION = 1
CLIP_SUFFIXES = (".mp4", ".mkv")  # mp4 first; mkv takes any codec if mp4 refuses one

# OBS names recordings after the moment they start: "2026-12-11 16-20-05.mkv".
_OBS_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})[ _](\d{2}-\d{2}-\d{2})")


class SidecarEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: EventType
    t_s: float  # seconds into the clip
    source_t_s: float  # seconds into the recording
    confidence: float


class ClipSidecar(BaseModel):
    """`<clip>.json`: what is in a clip, for search, compilations and retention."""

    model_config = ConfigDict(extra="forbid")

    app: Literal["finals-clipper"] = "finals-clipper"
    version: int = SIDECAR_VERSION
    clip: str  # file name of the clip, in the same folder
    created_at: datetime
    recorded_at: datetime  # wall time of the clip's first frame
    score: int
    counts: dict[EventType, int]
    source: str
    source_start_s: float  # where the clip really starts: a keyframe at or before the plan
    source_end_s: float
    planned_start_s: float  # recognises the clip when the recording is processed again
    events: list[SidecarEvent]
    # Set once the clip was re-encoded (`encode.py`), e.g. "av1_nvenc cq34"; None: as cut.
    encoded: str | None = None
    original_bytes: int | None = None  # its size as cut, before re-encoding
    title: str | None = None  # the name it was given by hand (renamed); None: as cut
    # Encodings ffmpeg failed with, once per failure (encode.py gives up after a few).
    failed_encodes: list[str] = Field(default_factory=list)
    # The keys held during the clip ([clip] keys): [seconds from its start, key, down].
    inputs: list[tuple[float, str, bool]] | None = None
    keys_burned: bool = False  # the key overlay is in the video itself (encode.py)

    def save(self, path: Path) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(path)


@dataclass(frozen=True, slots=True)
class ClipResult:
    planned: PlannedClip
    score: int
    path: Path | None  # None: not cut (dry run) or already there
    sidecar: ClipSidecar | None
    skipped: bool = False  # an earlier run already cut it
    replaced: Path | None = None  # an earlier clip of the same moment, deleted for this one


@dataclass(frozen=True, slots=True)
class ProcessResult:
    video: VideoInfo
    recorded_at: datetime
    events: list[GameEvent]
    clips: list[ClipResult]
    # Popups that appeared while the player was dead: a spectated teammate's (not clipped).
    dropped: list[GameEvent] = field(default_factory=list)


def recording_start(video: Path, duration_s: float) -> datetime:
    """When the recording started: from an OBS file name, else its mtime minus its length."""
    if match := _OBS_NAME.search(video.stem):
        try:
            return datetime.strptime(f"{match[1]} {match[2]}", "%Y-%m-%d %H-%M-%S")
        except ValueError:
            pass
    return datetime.fromtimestamp(video.stat().st_mtime) - timedelta(seconds=duration_s)


def score_tracks(
    video: Path,
    info: VideoInfo,
    config: AppConfig,
    kinds: Sequence[EventType],
    *,
    fps: float,
    hwaccel: str | None = None,
    threads: int = 1,
    on_frame: Callable[[float], None] | None = None,
) -> dict[EventType, NDArray[np.float32]]:
    """One decode of the recording; each event type is scored on its own ROI.

    ffmpeg crops the smallest region holding every ROI, and each detector looks at its
    own part of it, so adding an event type does not add a pass over the video. Template
    matching takes most of the time, and OpenCV lets go of the GIL while it runs, so
    `threads` frames are scored at once; the scores are the same as with one.
    """
    if not kinds:
        raise ValueError("no event types to detect")
    regions: dict[EventType, PixelRegion] = {}
    detectors: dict[EventType, TemplateDetector] = {}
    for kind in kinds:
        rule, roi = config.detection.get(kind), config.capture.roi.get(kind)
        if rule is None or roi is None:
            raise ValueError(f"{kind.value}: no detection rule or ROI in the config")
        region = PixelRegion(*roi.to_pixels(info.width, info.height))
        detectors[kind] = detector_for(rule, info.height, config.capture.template_resolution)
        detectors[kind].check_fits(region.width, region.height)
        regions[kind] = region
    union = PixelRegion(
        min(r.left for r in regions.values()),
        min(r.top for r in regions.values()),
        max(r.right for r in regions.values()),
        max(r.bottom for r in regions.values()),
    )
    views = {
        kind: (
            slice(r.top - union.top, r.bottom - union.top),
            slice(r.left - union.left, r.right - union.left),
        )
        for kind, r in regions.items()
    }
    scores: dict[EventType, list[float]] = {kind: [] for kind in kinds}

    def score(frame: GrayFrame) -> list[float]:
        return [detectors[kind].score(frame[rows, cols]) for kind, (rows, cols) in views.items()]

    def keep(t: float, values: list[float]) -> None:
        for kind, value in zip(views, values, strict=True):
            scores[kind].append(value)
        if on_frame is not None:
            on_frame(t)

    frames = read_roi_frames(video, union, fps=fps, hwaccel=hwaccel, info=info)
    if threads <= 1:
        for t, frame in frames:
            keep(t, score(frame))
    else:
        with ThreadPoolExecutor(threads, thread_name_prefix="score") as pool:
            pending: deque[tuple[float, Future[list[float]]]] = deque()
            for t, frame in frames:
                pending.append((t, pool.submit(score, frame)))
                if len(pending) >= 4 * threads:  # in order, and a bounded number in memory
                    done_t, future = pending.popleft()
                    keep(done_t, future.result())
            while pending:
                done_t, future = pending.popleft()
                keep(done_t, future.result())
    return {kind: np.asarray(track, dtype=np.float32) for kind, track in scores.items()}


def detect_events(
    tracks: dict[EventType, NDArray[np.float32]],
    config: AppConfig,
    fps: float,
    recorded_at: datetime,
) -> list[GameEvent]:
    events: list[GameEvent] = []
    for kind, track in tracks.items():
        rule = EventRule.from_config(config.detection[kind])
        events += find_events(track, fps, rule, kind, recorded_at)
    return sorted(events, key=lambda e: (e.at.mono, list(EventType).index(e.kind)))


def plan(events: Sequence[GameEvent], config: AppConfig, duration_s: float) -> list[PlannedClip]:
    clip = config.clip
    windows = {kind: Window(w.pre_roll_s, w.post_roll_s) for kind, w in clip.window.items()}
    return plan_clips(
        events,
        max_extension_s=clip.max_extension_s,
        default_window=Window(clip.pre_roll_s, clip.post_roll_s),
        windows=windows,
        bounds=(0.0, duration_s),
        merge_overlaps=True,
        merge_gap_s=clip.merge_gap_s,
    )


def process_recording(
    video: Path,
    config: AppConfig,
    *,
    output_dir: Path | None = None,
    kinds: Sequence[EventType] | None = None,
    fps: float | None = None,
    hwaccel: str | None = None,
    dry_run: bool = False,
    progress: Callable[[str, float, float], None] | None = None,
    now: Callable[[], datetime] = datetime.now,
    on_scored: Callable[[VideoInfo, dict[EventType, NDArray[np.float32]], float], None]
    | None = None,
) -> ProcessResult:
    """Detect, gate and cut. `on_scored(info, tracks, fps)` gets the score tracks of the pass
    once its clips are cut (session mode saves them as the recording's review scan)."""
    report = progress or (lambda stage, done, total: None)
    video = video.resolve()
    info = probe(video)
    rate = fps or float(config.capture.fps)
    recorded_at = recording_start(video, info.duration_s)
    chosen = list(kinds) if kinds else list(config.detection)

    tracks = score_tracks(
        video,
        info,
        config,
        chosen,
        fps=rate,
        hwaccel=hwaccel,
        threads=config.review.scan_threads,
        on_frame=lambda t: report("scan", t, info.duration_s),
    )
    events = detect_events(tracks, config, rate, recorded_at)
    events, dropped = gate_dead(video, info, events, config)
    planned = plan(events, config, info.duration_s)

    results = cut_planned(
        video,
        planned,
        config,
        output_dir or config.clip.output_dir,
        recorded_at,
        dry_run=dry_run,
        now=now,
        progress=report,
    )
    # Only now: a saved scan lets the clean-up delete the recording (`storage`), so it must
    # not be there while the recording's clips are not cut yet.
    if on_scored is not None:
        on_scored(info, tracks, rate)
    return ProcessResult(info, recorded_at, events, results, dropped)


def cut_planned(
    video: Path,
    planned: Sequence[PlannedClip],
    config: AppConfig,
    output_dir: Path,
    recorded_at: datetime,
    *,
    dry_run: bool = False,
    replace: bool = False,
    now: Callable[[], datetime] = datetime.now,
    cutter: Callable[[Path, Path, float, float], float] = cut_copy,
    progress: Callable[[str, float, float], None] | None = None,
) -> list[ClipResult]:
    """Cut every planned clip; a clip an earlier run cut (same planned start) is not cut again.

    With `replace`, such a clip is kept only if it holds the same events and score; otherwise
    the new clip is cut and the old one (with its sidecar) deleted once the new one is there.
    An earlier clip of this recording that no planned clip starts at but that overlaps one
    (the answers moved the clip's start) is deleted too. The reviewed cut uses it: corrected
    counts must reach the clip's name and score, and one moment must not end up in two clips.
    """
    report = progress or (lambda stage, done, total: None)
    done = (
        {}
        if dry_run
        else {
            round(sidecar.planned_start_s, 1): (path, sidecar)
            for path, sidecar in clips_from(output_dir, video)
        }
    )
    results: list[ClipResult] = []
    for n, clip in enumerate(planned, start=1):
        score = score_events(clip.events, config.scoring)
        old = done.get(round(clip.start_s, 1))
        if dry_run:
            results.append(ClipResult(clip, score, None, None))
        elif old is not None and (not replace or _same_clip(old[1], clip, score)):
            results.append(
                ClipResult(clip, score, old[0].with_name(old[1].clip), None, skipped=True)
            )
        else:
            path, sidecar = cut_clip(
                video, clip, score, config, output_dir, recorded_at, now(), cutter=cutter
            )
            replaced = None
            if old is not None:
                replaced = old[0].with_name(old[1].clip)
                replaced.unlink(missing_ok=True)
                old[0].unlink(missing_ok=True)
            results.append(ClipResult(clip, score, path, sidecar, replaced=replaced))
        report("cut", n, len(planned))
    if replace and not dry_run:
        used = {round(clip.start_s, 1) for clip in planned}
        for key, (sidecar_path, sidecar) in done.items():
            if key in used:
                continue
            i = next(
                (
                    i
                    for i, r in enumerate(results)
                    if r.planned.start_s < sidecar.source_end_s
                    and sidecar.source_start_s < r.planned.end_s
                ),
                None,
            )
            if i is None:
                continue  # a moment the answers dropped: not this function's call
            stale = sidecar_path.with_name(sidecar.clip)
            stale.unlink(missing_ok=True)
            sidecar_path.unlink(missing_ok=True)
            results[i] = with_changes(results[i], replaced=stale)
    return results


def _same_clip(sidecar: ClipSidecar, clip: PlannedClip, score: int) -> bool:
    return (
        sidecar.score == score
        and sidecar.counts == clip.counts
        and abs(sidecar.source_end_s - clip.end_s) < 0.05
    )


def gate_dead(
    video: Path,
    info: VideoInfo,
    events: list[GameEvent],
    config: AppConfig,
    *,
    read: Callable[[Path, float, PixelRegion], NDArray[np.uint8]] = read_region_at,
) -> tuple[list[GameEvent], list[GameEvent]]:
    """`(kept, dropped)`: drop events whose popup appeared while the player was dead,
    unless the popup has the player's own score row (see `detectors.score_row`).

    Looks at one frame per event (the first frame of its popup), and a few more for an
    event seen while dead, not at the whole recording: a match has a few dozen events, so
    this costs a fraction of a second each.
    """
    if not config.player_state.gate_while_dead or not events:
        return list(events), []
    not_own = not_own_reader(video, info, config, read=read)
    kept: list[GameEvent] = []
    dropped: list[GameEvent] = []
    for event in events:
        (dropped if not_own(event.kind, event.at.mono) else kept).append(event)
    return kept, dropped


def not_own_reader(
    video: Path,
    info: VideoInfo,
    config: AppConfig,
    *,
    read: Callable[[Path, float, PixelRegion], NDArray[np.uint8]] = read_region_at,
) -> Callable[[EventType, float], bool]:
    """`not_own(kind, t)`: the death bar was up when the popup appeared at `t` and the popup
    has no score row of the player's own. Frames that cannot be read count as alive."""
    bar = DeathBar.from_config(config.player_state)
    bar_region = bar.region(info.width, info.height)
    rows: list[ScoreRow] = []  # loaded on the first event seen while dead
    dead_seen: dict[float, bool] = {}

    def dead(t: float) -> bool:
        if t not in dead_seen:
            try:
                dead_seen[t] = bar.strip_is_dead(read(video, t, bar_region), info.height)
            except MediaError:
                dead_seen[t] = False
        return dead_seen[t]

    def not_own(kind: EventType, t: float) -> bool:
        if not dead(t):
            return False
        if not rows:
            rows.append(ScoreRow.from_config(config))
        row = rows[0]
        roi = config.capture.roi.get(kind)
        if roi is None or not row.knows(kind):
            return True
        region = PixelRegion(*roi.to_pixels(info.width, info.height))
        try:
            return not row.seen(lambda at: read(video, at, region), kind, t, info.height)
        except MediaError:
            return True

    return not_own


def cut_clip(
    video: Path,
    clip: PlannedClip,
    score: int,
    config: AppConfig,
    output_dir: Path,
    recorded_at: datetime,
    created_at: datetime,
    *,
    cutter: Callable[[Path, Path, float, float], float] = cut_copy,
) -> tuple[Path, ClipSidecar]:
    """Cut one clip into the output folder and write its sidecar; never overwrites."""
    request = ClipRequest(clip.events)
    errors: list[str] = []
    for suffix in CLIP_SUFFIXES:
        relative = clip_relative_path(request, config.clip.filename, suffix, score)
        final = free_name(output_dir / relative)
        part = final.with_name(f"{final.stem}.part{suffix}")
        part.parent.mkdir(parents=True, exist_ok=True)
        part.unlink(missing_ok=True)
        try:
            start = cutter(video, part, clip.start_s, clip.end_s)
        except MediaError as exc:
            errors.append(str(exc))
            continue
        part.replace(final)
        sidecar = ClipSidecar(
            clip=final.name,
            created_at=created_at,
            recorded_at=recorded_at + timedelta(seconds=start),
            score=score,
            counts=clip.counts,
            source=str(video),
            source_start_s=round(start, 3),
            source_end_s=round(clip.end_s, 3),
            planned_start_s=round(clip.start_s, 3),
            events=[
                SidecarEvent(
                    kind=e.kind,
                    t_s=round(e.at.mono - start, 3),
                    source_t_s=round(e.at.mono, 3),
                    confidence=round(e.confidence, 4),
                )
                for e in clip.events
            ],
        )
        sidecar.save(final.with_suffix(".json"))
        return final, sidecar
    raise MediaError("; ".join(errors))


def read_sidecars(output_dir: Path) -> Iterable[tuple[Path, ClipSidecar]]:
    """Every clipper sidecar under the folder; other JSON files are ignored."""
    if not output_dir.is_dir():
        return
    for path in sorted(output_dir.rglob("*.json")):
        try:
            yield path, ClipSidecar.model_validate_json(path.read_bytes())
        except (ValidationError, OSError):
            continue


def clips_from(output_dir: Path, video: Path) -> list[tuple[Path, ClipSidecar]]:
    """`(sidecar path, sidecar)` of every clip in the folder cut from this recording."""
    target = same_path(video)
    return [
        (path, sidecar)
        for path, sidecar in read_sidecars(output_dir)
        if same_path(Path(sidecar.source)) == target and path.with_name(sidecar.clip).is_file()
    ]


def same_path(path: Path) -> str:
    """A path in the form two paths of the same file compare equal in (case, separators)."""
    return os.path.normcase(path.resolve())


def existing_clips(output_dir: Path, video: Path) -> dict[float, Path]:
    """Clips an earlier run cut from this recording, by planned start (0.1 s)."""
    return {
        round(sidecar.planned_start_s, 1): path.with_name(sidecar.clip)
        for path, sidecar in clips_from(output_dir, video)
    }


GB = 1024**3


def prune(
    output_dir: Path,
    *,
    keep_min_score: float,
    keep_low_days: float,
    now: datetime,
    max_total_bytes: int = 0,
    dry_run: bool = False,
) -> list[Path]:
    """Delete clips scoring below `keep_min_score` that are older than `keep_low_days`.

    Then, if the clips left take more than `max_total_bytes` (0: no limit), delete the
    lowest-scoring ones, the oldest first among equals, until they fit.

    Only clips this tool cut are touched: a clip is deleted together with its sidecar,
    and only when the sidecar names it. A clip that was renamed is kept: someone chose it.
    Their sizes are the clip files' only.
    """
    cutoff = now - timedelta(days=keep_low_days)
    removed: list[Path] = []
    left: list[tuple[Path, ClipSidecar, int]] = []
    for path, sidecar in read_sidecars(output_dir):
        clip = path.with_name(sidecar.clip)
        if sidecar.title:
            continue  # renamed by hand: neither deleted nor counted against the limit
        if keep_min_score > 0 and sidecar.score < keep_min_score and sidecar.created_at <= cutoff:
            removed.append(clip)
            if not dry_run:
                clip.unlink(missing_ok=True)
                path.unlink(missing_ok=True)
        elif max_total_bytes > 0:
            left.append((path, sidecar, _size(clip)))
    total = sum(size for _, _, size in left)
    for path, sidecar, size in sorted(left, key=lambda c: (c[1].score, c[1].created_at)):
        if total <= max_total_bytes:
            break
        clip = path.with_name(sidecar.clip)
        removed.append(clip)
        total -= size
        if not dry_run:
            clip.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
    return removed


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
