"""`review.json`: the candidates found in one recording and the human verdicts on them.

This file is the labelled dataset: evaluation, threshold tuning and the player-state
detector are all built from it, so its format is versioned and validated.
"""

from __future__ import annotations

import itertools
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Self

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from finals_clipper.config import Roi
from finals_clipper.events import EventType

if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray

FORMAT_VERSION = 1
SESSION_FILE = "review.json"
SCORES_FILE = "scores.npy"
SEGMENTS_DIR = "segments"


class Verdict(StrEnum):
    CONFIRMED = "confirmed"  # Y: the tool is right
    REJECTED = "rejected"  # N: nothing happened, false positive
    SPECTATING = "spectating"  # S: the player is dead and watching a teammate


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class CandidateEvent(_Model):
    kind: EventType
    t: float = Field(ge=0, description="seconds from the start of the video")
    confidence: float


class Candidate(_Model):
    id: int
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    events: list[CandidateEvent]
    peak_score: float
    segment: str = Field(description="file name inside the segments folder")
    verdict: Verdict | None = None
    kills: int | None = Field(default=None, ge=0, description="corrected count, if different")

    @property
    def detected_count(self) -> int:
        """Events the tool found; a review session holds one event kind."""
        return len(self.events)


class MissedMark(_Model):
    """An event the tool did not find, marked by hand while watching (key M)."""

    t: float = Field(ge=0)
    kind: EventType = EventType.ELIMINATION


class ScanSettings(_Model):
    event: EventType
    roi: Roi
    region_px: tuple[int, int, int, int]
    templates: list[str]
    candidate_threshold: float
    working_threshold: float
    consecutive_frames: int
    cooldown_s: float
    fps: float
    pre_roll_s: float
    post_roll_s: float
    max_extension_s: float


class VideoMeta(_Model):
    path: str
    width: int
    height: int
    duration_s: float
    fps: float
    codec: str


class ReviewSession(_Model):
    version: int = FORMAT_VERSION
    created_at: datetime
    video: VideoMeta
    settings: ScanSettings
    candidates: list[Candidate] = Field(default_factory=list)
    missed: list[MissedMark] = Field(default_factory=list)

    @property
    def reviewed_count(self) -> int:
        return sum(1 for c in self.candidates if c.verdict is not None)

    def candidate(self, candidate_id: int) -> Candidate:
        for c in self.candidates:
            if c.id == candidate_id:
                return c
        raise KeyError(candidate_id)

    def save(self, path: Path) -> None:
        """Write atomically, so a crash mid-write never corrupts the labels."""
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> Self:
        session = cls.model_validate_json(path.read_text(encoding="utf-8"))
        if session.version != FORMAT_VERSION:
            raise ValueError(f"{path}: unsupported review format version {session.version}")
        return session


def review_dir_for(video: Path, event: EventType = EventType.ELIMINATION) -> Path:
    """`D:/rec/match.mkv` -> `D:/rec/match.elimination.review/`: one review per event kind."""
    return video.with_name(f"{video.stem}.{event.value}.review")


def save_scores(path: Path, scores: NDArray[np.float32]) -> None:
    np.save(path, scores.astype(np.float32), allow_pickle=False)


def load_scores(path: Path) -> NDArray[np.float32]:
    return np.asarray(np.load(path, allow_pickle=False), dtype=np.float32)


def bin_scores(scores: NDArray[np.float32], bins: int) -> list[float]:
    """Max score per bin: keeps every peak visible however long the video is."""
    if bins <= 0:
        raise ValueError("bins must be positive")
    if scores.size == 0:
        return []
    bins = min(bins, int(scores.size))
    edges = np.linspace(0, scores.size, bins + 1).astype(int)
    return [float(scores[a:b].max()) for a, b in itertools.pairwise(edges.tolist())]
