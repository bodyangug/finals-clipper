"""Clips on disk: cut from a saved buffer, described by a sidecar JSON, pruned.

`plan` turns events into clip windows, `cut_clip` cuts one without re-encoding and writes
`<clip>.json` next to it, `read_sidecars` lists what is there, and `prune` applies the
retention rule (low-scoring clips are deleted after a few days).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from finals_clipper.clips import ClipRequest, clip_relative_path, free_name
from finals_clipper.events import EventType
from finals_clipper.media import MediaError, cut_copy
from finals_clipper.planner import PlannedClip, Window, plan_clips

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path

    from finals_clipper.config import AppConfig
    from finals_clipper.events import GameEvent

SIDECAR_VERSION = 1
CLIP_SUFFIXES = (".mp4", ".mkv")  # mp4 first; mkv takes any codec if mp4 refuses one
GB = 1024**3


class SidecarEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: EventType
    t_s: float  # seconds into the clip
    source_t_s: float  # seconds into the saved buffer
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
    source: str  # the saved buffer it was cut from
    source_start_s: float  # where the clip really starts: a keyframe at or before the plan
    source_end_s: float
    planned_start_s: float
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


def plan(events: Sequence[GameEvent], config: AppConfig, duration_s: float) -> list[PlannedClip]:
    clip = config.clip
    windows = {kind: Window(w.pre_roll_s, w.post_roll_s) for kind, w in clip.window.items()}
    return plan_clips(
        events,
        default_window=Window(clip.pre_roll_s, clip.post_roll_s),
        windows=windows,
        bounds=(0.0, duration_s),
        merge_gap_s=clip.merge_gap_s,
    )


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
