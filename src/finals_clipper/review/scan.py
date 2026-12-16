"""Scan a recording: score every frame and find the candidate events to review."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np

from finals_clipper.detectors.template import TemplateDetector, size_factor, work_shrink
from finals_clipper.engine import EventEngine, EventRule
from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.media import PixelRegion, probe, read_roi_frames
from finals_clipper.planner import PlannedClip, Window, plan_clips
from finals_clipper.review.store import (
    SCORES_FILE,
    SESSION_FILE,
    Candidate,
    CandidateEvent,
    ReviewSession,
    ScanSettings,
    VideoMeta,
    save_scores,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from numpy.typing import NDArray

    from finals_clipper.config import AppConfig, Roi
    from finals_clipper.detectors.base import FrameScorer
    from finals_clipper.media import GrayFrame, VideoInfo


@dataclass(frozen=True, slots=True)
class ScanOptions:
    event: EventType
    roi: Roi
    templates: tuple[Path, ...]
    candidate_threshold: float
    working_threshold: float
    consecutive_frames: int
    cooldown_s: float
    max_extension_s: float
    fps: float = 30.0
    pre_roll_s: float = 8.0
    post_roll_s: float = 4.0
    hwaccel: str | None = None
    scales: tuple[float, ...] = (1.0,)
    template_resolution: tuple[int, int] | None = None

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        event: EventType = EventType.ELIMINATION,
        *,
        roi: Roi | None = None,
        templates: Iterable[Path] | None = None,
        candidate_threshold: float | None = None,
        fps: float = 30.0,
        pre_roll_s: float = 8.0,
        post_roll_s: float = 4.0,
        hwaccel: str | None = None,
    ) -> ScanOptions:
        """Settings from config.toml, with command-line overrides.

        Candidates use the *lower* edge of the uncertainty zone (`uncertain_low`), not the
        working threshold: it is cheap to reject a false candidate and impossible to review
        one that was never shown.
        """
        rule = config.detection.get(event)
        chosen_roi = roi or config.capture.roi.get(event)
        chosen_templates = tuple(templates) if templates else tuple(rule.templates if rule else ())
        if chosen_roi is None:
            raise ValueError(f"no ROI for {event.value}: pass --roi or calibrate first")
        if not chosen_templates:
            raise ValueError(f"no templates for {event.value}: pass --template or calibrate first")
        return cls(
            event=event,
            roi=chosen_roi,
            templates=chosen_templates,
            candidate_threshold=(
                candidate_threshold
                if candidate_threshold is not None
                else (rule.uncertain_low if rule else 0.65)
            ),
            working_threshold=rule.threshold if rule else 0.8,
            consecutive_frames=rule.consecutive_frames if rule else 2,
            cooldown_s=rule.cooldown_s if rule else 1.2,
            max_extension_s=config.clip.max_extension_s,
            fps=fps,
            pre_roll_s=pre_roll_s,
            post_roll_s=post_roll_s,
            hwaccel=hwaccel,
            scales=tuple(rule.scales) if rule else (1.0,),
            template_resolution=config.capture.template_resolution,
        )


def score_frames(
    frames: Iterable[tuple[float, GrayFrame]],
    scorer: FrameScorer,
    on_frame: Callable[[float], None] | None = None,
) -> NDArray[np.float32]:
    scores: list[float] = []
    for t, frame in frames:
        scores.append(scorer.score(frame))
        if on_frame is not None:
            on_frame(t)
    return np.asarray(scores, dtype=np.float32)


def find_events(
    scores: NDArray[np.float32],
    fps: float,
    rule: EventRule,
    kind: EventType,
    wall_start: datetime,
) -> list[GameEvent]:
    """Run the event engine over a precomputed score track (cheap: no video decoding).

    The engine confirms an event a few frames after the popup starts to fade in, so its
    confidence is an early, low score. Here the whole track is known, so each event gets
    the peak score over the cooldown that follows it (up to the next event) instead.
    """
    engine = EventEngine({kind: rule}, max_frame_gap_s=max(0.5, 3.0 / fps))
    events: list[GameEvent] = []
    # Below-threshold frames only break the streak and re-arm, and doing that twice changes
    # nothing. So the engine gets the frames at or above the threshold plus the one frame
    # after each such run: the same events, a small fraction of the frames. Evaluation
    # replays a long recording under many settings, so this matters there.
    above = scores.astype(np.float64) >= rule.threshold  # compare as the engine does
    keep = above.copy()
    keep[1:] |= above[:-1]
    for i in np.flatnonzero(keep).tolist():
        t = i / fps
        at = Timestamp(mono=t, wall=wall_start + timedelta(seconds=t))
        events += engine.feed(at, {kind: float(scores[i])})

    span = max(1, round(rule.cooldown_s * fps))
    starts = [round(e.at.mono * fps) for e in events]
    peaked: list[GameEvent] = []
    for n, (event, first) in enumerate(zip(events, starts, strict=True)):
        last = min(first + span, starts[n + 1] if n + 1 < len(starts) else scores.size)
        peak = float(scores[first:last].max()) if last > first else event.confidence
        peaked.append(replace(event, confidence=max(event.confidence, min(1.0, peak))))
    return peaked


def to_candidates(clips: Iterable[PlannedClip]) -> list[Candidate]:
    candidates: list[Candidate] = []
    for i, clip in enumerate(clips, start=1):
        candidates.append(
            Candidate(
                id=i,
                start_s=round(clip.start_s, 3),
                end_s=round(clip.end_s, 3),
                events=[
                    CandidateEvent(kind=e.kind, t=round(e.at.mono, 3), confidence=e.confidence)
                    for e in clip.events
                ],
                peak_score=max(e.confidence for e in clip.events),
            )
        )
    return candidates


def scan_video(
    video: Path,
    out_dir: Path,
    options: ScanOptions,
    progress: Callable[[str, float, float], None] | None = None,
) -> ReviewSession:
    """Score one event kind with `options` (ROI and templates may differ from the config).

    Writes `scores.npy` and `review.json` into `out_dir`. `scan_recording` in
    `review.library` scans every configured kind in one pass instead.
    """
    report = progress or (lambda stage, done, total: None)
    info = probe(video)
    region = PixelRegion(*options.roi.to_pixels(info.width, info.height))
    factor = size_factor(info.height, options.template_resolution)
    shrink = work_shrink(factor)
    detector = TemplateDetector.from_files(
        list(options.templates), [s * factor * shrink for s in options.scales], shrink=shrink
    )
    detector.check_fits(region.width, region.height)
    frames = read_roi_frames(video, region, fps=options.fps, hwaccel=options.hwaccel, info=info)
    scores = score_frames(frames, detector, lambda t: report("scan", t, info.duration_s))
    session = build_session(video, info, scores, options)
    write_session(out_dir, session, scores)
    return session


def build_session(
    video: Path,
    info: VideoInfo,
    scores: NDArray[np.float32],
    options: ScanOptions,
    dead_at: Callable[[float], bool] | None = None,
) -> ReviewSession:
    """Candidates from a score track; `dead_at(t)` flags popups that appeared while dead."""
    wall_start = datetime.fromtimestamp(video.stat().st_mtime) - timedelta(seconds=info.duration_s)
    rule = EventRule(options.candidate_threshold, options.consecutive_frames, options.cooldown_s)
    events = find_events(scores, options.fps, rule, options.event, wall_start)
    clips = plan_clips(
        events,
        max_extension_s=options.max_extension_s,
        default_window=Window(options.pre_roll_s, options.post_roll_s),
        bounds=(0.0, info.duration_s),
    )
    candidates = to_candidates(clips)
    if dead_at is not None:
        for c in candidates:
            for e in c.events:
                e.dead = dead_at(e.t)
    return ReviewSession(
        created_at=datetime.now(),
        video=VideoMeta(
            path=str(video.resolve()),
            width=info.width,
            height=info.height,
            duration_s=info.duration_s,
            fps=info.fps,
            codec=info.codec,
        ),
        settings=ScanSettings(
            event=options.event,
            roi=options.roi,
            region_px=options.roi.to_pixels(info.width, info.height),
            templates=[str(p) for p in options.templates],
            candidate_threshold=options.candidate_threshold,
            working_threshold=options.working_threshold,
            consecutive_frames=options.consecutive_frames,
            cooldown_s=options.cooldown_s,
            fps=options.fps,
            pre_roll_s=options.pre_roll_s,
            post_roll_s=options.post_roll_s,
            max_extension_s=options.max_extension_s,
        ),
        candidates=candidates,
    )


def write_session(out_dir: Path, session: ReviewSession, scores: NDArray[np.float32]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    save_scores(out_dir / SCORES_FILE, scores)
    session.save(out_dir / SESSION_FILE)
