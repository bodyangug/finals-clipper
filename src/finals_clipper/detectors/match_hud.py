"""Is a match on screen? Looks for the key labels under the loadout (Q 1 2 3 4), bottom right.

They are on screen for the whole match, dimmed while the player is dead, and gone in the
menus, the lobby, the round countdown, the bracket and the summary. They are semi-transparent,
so the template is not a picture but their edges: the edges that stayed put across ~100
in-match frames of two recordings (templates/match_hud.png, cut at 2560x1440). A frame
scores the share of those edges it has, minus the share any background edges would give.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import cv2
import numpy as np

from finals_clipper.detectors.template import read_gray

if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray

REF_HEIGHT = 1440  # the template's frame height; the HUD scales with the height
# The template's top-left corner, counted from the frame's bottom-right corner (the HUD is
# anchored there, so other aspect ratios work too), and how far the HUD may be off from it.
FROM_RIGHT, FROM_BOTTOM = 469, 126
SLACK = 8
_DILATE = np.ones((3, 3), np.uint8)


class MatchHud:
    """`score(frame)`: ~0 without the HUD, ~0.5-0.9 with it; `in_match` compares to a threshold."""

    def __init__(self, edges: NDArray[np.bool_], threshold: float, frame_width: int = 1280) -> None:
        if edges.ndim != 2 or not edges.any():
            raise ValueError("the match HUD template has no edges")
        self.edges = edges
        self.threshold = threshold
        self.frame_width = frame_width  # how wide a frame to ask the recorder for

    @classmethod
    def from_file(cls, path: Path, threshold: float) -> MatchHud:
        return cls(read_gray(path) > 127, threshold)

    def score(self, frame: NDArray[np.uint8]) -> float:
        gray = frame if frame.ndim == 2 else cv2.cvtColor(frame[..., :3], cv2.COLOR_BGR2GRAY)
        height, width = gray.shape
        k = height / REF_HEIGHT
        th, tw = self.edges.shape
        x0 = round(width - (FROM_RIGHT + SLACK) * k)
        y0 = round(height - (FROM_BOTTOM + SLACK) * k)
        x1, y1 = x0 + round((tw + 2 * SLACK) * k), y0 + round((th + 2 * SLACK) * k)
        if x0 < 0 or y0 < 0 or x1 > width or y1 > height or x1 - x0 < 8 or y1 - y0 < 8:
            return 0.0
        box = cv2.resize(gray[y0:y1, x0:x1], (tw + 2 * SLACK, th + 2 * SLACK))
        seen = cv2.dilate(cv2.Canny(box, 40, 120), _DILATE) > 0
        best = 0.0
        for dy in range(0, 2 * SLACK + 1, 2):
            for dx in range(0, 2 * SLACK + 1, 2):
                window = seen[dy : dy + th, dx : dx + tw]
                found, chance = float(window[self.edges].mean()), float(window.mean())
                best = max(best, (found - chance) / (1.0 - chance + 1e-6))
        return best

    def in_match(self, frame: NDArray[np.uint8]) -> bool:
        return self.score(frame) >= self.threshold
