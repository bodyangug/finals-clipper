"""Template matching: the main, cheapest detector."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import cv2
import numpy as np

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from finals_clipper.media import GrayFrame


class TemplateError(ValueError):
    """A template is missing, unreadable, flat, or does not fit the ROI."""


def read_gray(path: Path) -> GrayFrame:
    """Read an image as 8-bit gray. Works with non-ASCII paths, unlike `cv2.imread` on Windows."""
    try:
        data = np.fromfile(path, dtype=np.uint8)
    except OSError as exc:
        raise TemplateError(f"cannot read template {path}: {exc}") from exc
    image = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise TemplateError(f"{path} is not an image")
    return np.asarray(image, dtype=np.uint8)


class TemplateDetector:
    """Best normalised correlation (TM_CCOEFF_NORMED) of any template anywhere in the ROI."""

    def __init__(self, templates: Sequence[GrayFrame]) -> None:
        if not templates:
            raise TemplateError("at least one template is required")
        for i, tpl in enumerate(templates):
            if tpl.ndim != 2 or tpl.dtype != np.uint8:
                raise TemplateError(f"template #{i} must be a 2-D uint8 gray image")
            if float(tpl.std()) == 0.0:
                raise TemplateError(f"template #{i} is a flat colour and cannot be matched")
        self._templates = [np.ascontiguousarray(t) for t in templates]

    @classmethod
    def from_files(cls, paths: Sequence[Path]) -> TemplateDetector:
        return cls([read_gray(p) for p in paths])

    @property
    def max_size(self) -> tuple[int, int]:
        """`(width, height)` of the largest template, i.e. the smallest usable ROI."""
        return (
            max(t.shape[1] for t in self._templates),
            max(t.shape[0] for t in self._templates),
        )

    def check_fits(self, width: int, height: int) -> None:
        need_w, need_h = self.max_size
        if need_w > width or need_h > height:
            raise TemplateError(
                f"template {need_w}x{need_h} is larger than the ROI {width}x{height} px; "
                "recalibrate, or the video resolution differs from the one the template came from"
            )

    def score(self, frame: GrayFrame) -> float:
        best = 0.0
        for tpl in self._templates:
            if tpl.shape[0] > frame.shape[0] or tpl.shape[1] > frame.shape[1]:
                raise TemplateError(
                    f"template {tpl.shape[::-1]} larger than frame {frame.shape[::-1]}"
                )
            result = cv2.matchTemplate(frame, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, _ = cv2.minMaxLoc(result)
            value = float(max_val)
            if math.isfinite(value):  # a flat frame region yields NaN/inf
                best = max(best, value)
        return min(best, 1.0)
