"""Is a popup the player's own? Look for its score row.

The player's own kill or assist popup has a yellow score row under it ("ELIMINATION | +250",
"ASSIST | +100"); a spectated teammate's popup has none. So an event whose popup appears
while the player is dead (the death bar is up) is still the player's own when the row is
there: an assist for damage dealt before dying, credited after.

The row is found by its word ("ELIMINATION", "ASSIST") in a map of how yellow each pixel is
(min(R, G) - B): white snow, grey concrete and the white popup header all come out dark,
so the yellow text stands out on any background.

Measured on 30 reviewed recordings (2026-12-13): own events 0.81-1.00, spectated teammates'
0.14-0.47.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import cv2
import numpy as np

from finals_clipper.detectors.template import resize_template, size_factor

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from numpy.typing import NDArray

    from finals_clipper.config import AppConfig
    from finals_clipper.events import EventType

# Seconds after the popup appears at which the row is looked for: the row slides in with the
# popup, so its first frame may not show it yet.
SAMPLES_S = (0.3, 0.8, 1.3)


def yellowness(bgr: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """min(R, G) - B per pixel, clipped to 0..255: high for yellow, ~0 for white and grey."""
    b, g, r = (c.astype(np.int16) for c in cv2.split(np.ascontiguousarray(bgr)))
    return np.clip(np.minimum(r, g) - b, 0, 255).astype(np.uint8)


class ScoreRow:
    """Score-row word templates (yellowness maps) per event kind, cut at `template_height`."""

    def __init__(
        self,
        templates: Mapping[EventType, NDArray[np.uint8]],
        threshold: float,
        template_resolution: tuple[int, int] | None = None,
    ) -> None:
        self._templates = dict(templates)
        self.threshold = threshold
        self._resolution = template_resolution
        self._sized: dict[tuple[EventType, int], NDArray[np.uint8]] = {}

    @classmethod
    def from_files(
        cls,
        paths: Mapping[EventType, Path],
        threshold: float,
        template_resolution: tuple[int, int] | None = None,
    ) -> ScoreRow:
        templates: dict[EventType, NDArray[np.uint8]] = {}
        for kind, path in paths.items():
            image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if image is None or image.size == 0:
                raise ValueError(f"cannot read the score-row template {path}")
            templates[kind] = np.asarray(image, dtype=np.uint8)
        return cls(templates, threshold, template_resolution)

    @classmethod
    def from_config(cls, config: AppConfig) -> ScoreRow:
        state = config.player_state
        resolution = config.capture.template_resolution
        return cls.from_files(state.own_row_templates, state.own_row_threshold, resolution)

    def knows(self, kind: EventType) -> bool:
        return kind in self._templates

    def score(self, region: NDArray[np.uint8], kind: EventType, frame_height: int) -> float:
        """Best match of the kind's row word in a BGR crop of a `frame_height`-pixel frame."""
        template = self._template(kind, frame_height)
        if template is None:
            return 0.0
        yellow = yellowness(region)
        if template.shape[0] > yellow.shape[0] or template.shape[1] > yellow.shape[1]:
            return 0.0
        result = cv2.matchTemplate(yellow, template, cv2.TM_CCOEFF_NORMED)
        best = float(np.nan_to_num(result, nan=0.0, posinf=0.0, neginf=0.0).max())
        return min(1.0, best)

    def seen(
        self, read: Callable[[float], NDArray[np.uint8]], kind: EventType, at_s: float, height: int
    ) -> bool:
        """Whether the row shows in any of the frames `read(t)` gives after the popup at `at_s`."""
        if not self.knows(kind):
            return False
        return any(self.score(read(at_s + dt), kind, height) >= self.threshold for dt in SAMPLES_S)

    def _template(self, kind: EventType, frame_height: int) -> NDArray[np.uint8] | None:
        key = (kind, frame_height)
        if key not in self._sized:
            base = self._templates.get(kind)
            if base is None:
                return None
            factor = size_factor(frame_height, self._resolution)
            self._sized[key] = base if factor == 1.0 else resize_template(base, factor)
        return self._sized[key]
