from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from finals_clipper.media import GrayFrame


class FrameScorer(Protocol):
    def score(self, frame: GrayFrame) -> float:
        """Confidence in [0, 1] that the event is visible in this ROI frame."""
        ...
