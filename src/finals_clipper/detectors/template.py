"""Template matching: the main, cheapest detector."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import cv2
import numpy as np

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from finals_clipper.config import DetectionConfig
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


MIN_TEMPLATE_PX = 8


def resize_template(tpl: GrayFrame, scale: float) -> GrayFrame:
    if scale == 1.0:
        return tpl
    h, w = tpl.shape
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    return np.asarray(cv2.resize(tpl, size, interpolation=interp), dtype=np.uint8)


class TemplateDetector:
    """Best normalised correlation (TM_CCOEFF_NORMED) of any template anywhere in the ROI.

    Each template is tried at every scale in `scales`: matching does not tolerate a size
    difference (a popup 10 % smaller scores ~0.55 instead of ~0.95), and the HUD's size
    depends on the screen resolution and the game's settings.
    """

    def __init__(self, templates: Sequence[GrayFrame], scales: Sequence[float] = (1.0,)) -> None:
        if not templates:
            raise TemplateError("at least one template is required")
        if not scales or any(not (s > 0 and math.isfinite(s)) for s in scales):
            raise TemplateError(f"template scales must be positive numbers, got {list(scales)}")
        variants: list[GrayFrame] = []
        for i, tpl in enumerate(templates):
            if tpl.ndim != 2 or tpl.dtype != np.uint8:
                raise TemplateError(f"template #{i} must be a 2-D uint8 gray image")
            if float(tpl.std()) == 0.0:
                raise TemplateError(f"template #{i} is a flat colour and cannot be matched")
            for scale in scales:
                sized = resize_template(tpl, scale)
                if min(sized.shape) < MIN_TEMPLATE_PX:
                    raise TemplateError(
                        f"template #{i} at scale {scale:.3g} is only "
                        f"{sized.shape[1]}x{sized.shape[0]} px"
                    )
                variants.append(np.ascontiguousarray(sized))
        self.scales = tuple(scales)
        self._templates = variants

    @classmethod
    def from_files(
        cls, paths: Sequence[Path], scales: Sequence[float] = (1.0,)
    ) -> TemplateDetector:
        return cls([read_gray(p) for p in paths], scales)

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


def size_factor(frame_height: int, template_resolution: tuple[int, int] | None) -> float:
    """How much smaller (or larger) the HUD is in this frame than where the templates were cut.

    The HUD scales with the screen height, so a 1080p recording of a 1440p game needs the
    templates at 0.75. Without a known template resolution nothing is rescaled.
    """
    if not template_resolution:
        return 1.0
    return frame_height / template_resolution[1]


def detector_for(
    rule: DetectionConfig, frame_height: int, template_resolution: tuple[int, int] | None
) -> TemplateDetector:
    """The rule's templates at its scales, adjusted to this frame size."""
    factor = size_factor(frame_height, template_resolution)
    return TemplateDetector.from_files(rule.templates, [s * factor for s in rule.scales])
