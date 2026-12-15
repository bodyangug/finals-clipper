"""Is the player dead? Read from the red bar the game shows across the bottom of the screen.

The bar is there on every death screen: "ELIMINATED BY: <name>" in the first second, then
"RESPAWN AVAILABLE IN NN" (killcam, spectating a teammate) or "TEAM RESPAWNING IN NN" (team
wiped, free camera). Two signs, both needed:

* **Its top edge**: a straight horizontal step in brightness right across the screen, at the
  same height on every death screen. A red floor in view, even one that fills the bottom of
  the screen, has no such edge.
* **Its hue**: red. Hue, not brightness: the scoreboard (Tab) darkens the bar to half its
  brightness and a flash washes it out towards pink, and both keep the hue.

Measured on 2026-12-11 recordings at 1080p: the edge spans 0.92-1.00 of the width on death
screens (also under the scoreboard and a flash) and 0.26-0.43 alive, red floors included.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import cv2
import numpy as np

from finals_clipper.media import PixelRegion

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from numpy.typing import NDArray

    from finals_clipper.config import PlayerStateConfig
    from finals_clipper.events import GameEvent

_X0, _X1 = 0.03, 0.97  # the bar spans the full width; stay clear of the screen edges
_SEARCH = 0.012  # look for the top edge this far (of the height) above and below `top`
_BODY = (0.95, 0.99)  # rows of the bar below its top edge, for the hue
_MIN_STEP = 40  # brightness step (sum of B, G, R) that counts as an edge in a column


@dataclass(frozen=True, slots=True)
class BarReading:
    edge: float  # share of columns with a sharp step at the bar's top edge
    red: float  # share of the bar's pixels with a red hue

    def dead(self, min_edge: float, min_red: float) -> bool:
        return self.edge >= min_edge and self.red >= min_red


def edge_share(strip: NDArray[np.uint8], rows: range, gap: int) -> float:
    """Best share, over `rows`, of columns whose brightness steps from `y - gap` to `y + gap`."""
    first = max(0, rows.start - gap)  # only the rows a comparison reads are summed
    part = np.ascontiguousarray(strip[first : rows.stop + gap])
    if part.size == 0:
        return 0.0
    b, g, r = cv2.split(part)[:3]  # OBS screenshots come with an alpha channel
    total = cv2.add(cv2.add(b, g, dtype=cv2.CV_16S), r, dtype=cv2.CV_16S)  # B + G + R
    best = 0.0
    for y in rows:
        if y - gap < 0 or y + gap >= strip.shape[0]:
            continue
        at = y - first
        step = np.abs(total[at + gap] - total[at - gap])
        best = max(best, float((step > _MIN_STEP).mean()))
    return best


def red_share(bgr: NDArray[np.uint8]) -> float:
    """Share of pixels with a red hue that is neither grey nor near black."""
    if bgr.size == 0:
        return 0.0
    hsv = cv2.cvtColor(np.ascontiguousarray(bgr), cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    return float((((h < 8) | (h > 165)) & (s > 60) & (v > 40)).mean())


@dataclass(frozen=True, slots=True)
class DeathBar:
    top: float = 0.931  # top edge of the bar, as a fraction of the screen height
    min_edge: float = 0.7
    min_red: float = 0.5

    @classmethod
    def from_config(cls, cfg: PlayerStateConfig) -> DeathBar:
        return cls(cfg.dead_bar_top, cfg.dead_bar_min_edge, cfg.dead_bar_min_red)

    def region(self, width: int, height: int) -> PixelRegion:
        """The part of the frame a reading needs: from above the top edge to the bottom."""
        return PixelRegion(
            round(_X0 * width),
            self._strip_top(height),
            round(_X1 * width),
            min(height, round(_BODY[1] * height) + 1),
        )

    def read(self, frame: NDArray[np.uint8]) -> BarReading:
        """Reading for a full BGR frame."""
        height, width = frame.shape[:2]
        r = self.region(width, height)
        return self.read_strip(frame[r.top : r.bottom, r.left : r.right], height)

    def read_strip(self, strip: NDArray[np.uint8], height: int) -> BarReading:
        """Reading for a frame already cropped to `region()` of a `height`-pixel screen."""
        top = self._strip_top(height)
        lo = round((self.top - _SEARCH) * height) - top
        hi = round((self.top + _SEARCH) * height) - top
        edge = edge_share(strip, range(lo, hi + 1), self._gap(height))
        body = strip[round(_BODY[0] * height) - top : round(_BODY[1] * height) - top]
        return BarReading(edge, red_share(body))

    def is_dead(self, frame: NDArray[np.uint8]) -> bool:
        return self.read(frame).dead(self.min_edge, self.min_red)

    def strip_is_dead(self, strip: NDArray[np.uint8], height: int) -> bool:
        return self.read_strip(strip, height).dead(self.min_edge, self.min_red)

    def _strip_top(self, height: int) -> int:
        return max(0, round((self.top - _SEARCH) * height) - self._gap(height) - 1)

    @staticmethod
    def _gap(height: int) -> int:
        """Rows above and below a candidate edge row that are compared (~3 px at 1080p)."""
        return max(2, round(0.0028 * height))


def split_by_life(
    events: Iterable[GameEvent], dead_at: Callable[[float], bool]
) -> tuple[list[GameEvent], list[GameEvent]]:
    """`(kept, dropped)`: dropped are the events whose popup appeared while the player was dead.

    `dead_at(t)` tells whether the player was dead at `t` seconds (the event's `at.mono`,
    the first frame of its popup).
    """
    kept: list[GameEvent] = []
    dropped: list[GameEvent] = []
    for event in events:
        (dropped if dead_at(event.at.mono) else kept).append(event)
    return kept, dropped
