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
# The first look is at half size, a sixteenth of the work (see `TemplateDetector`).
COARSE = 0.5
# Half size scored at most 0.12 under full size wherever full size reached 0.5 (37 000 frames
# of 5 recordings, 2026-12-14), so the gate sits 0.2 under the lowest score that matters. There
# the full-size match ran on 6-15 % of the frames for kills and assists, 23-49 % for revives.
COARSE_MARGIN = 0.2


def half_size(image: GrayFrame) -> GrayFrame:
    return shrunk(image, COARSE)


def shrunk(image: GrayFrame, factor: float) -> GrayFrame:
    """`image` made `factor` (<= 1) times smaller; the same image at 1."""
    if factor == 1.0:
        return image
    h, w = image.shape
    size = (max(1, round(w * factor)), max(1, round(h * factor)))
    return np.asarray(cv2.resize(image, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)


def best_match(frame: GrayFrame, template: GrayFrame) -> float:
    result = cv2.matchTemplate(frame, template, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, _ = cv2.minMaxLoc(result)
    value = float(max_val)
    return value if math.isfinite(value) else 0.0  # a flat frame region yields NaN/inf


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

    With a `coarse_gate`, coarse to fine: the ROI and the templates are first matched at
    half size. Where that stays under the gate, its value is the score; otherwise the
    full-size match is. Most frames without a popup stay under it, and every score that can
    reach the gate's rule's bars is the full-size one (`coarse_gate`).

    With `shrink` < 1 every ROI is made that much smaller before it is matched (the scales
    must already account for it), so a 4K screen costs what the templates' own screen does:
    matching costs grow with the ROI's area times the template's, ~2.2x per kind at 4K
    against 1440p, and the smaller copy scores the same (54 popups of 1440p clips shown at
    4K: -0.01 at most, 2026-12-16).
    """

    def __init__(
        self,
        templates: Sequence[GrayFrame],
        scales: Sequence[float] = (1.0,),
        coarse_gate: float | None = None,
        shrink: float = 1.0,
    ) -> None:
        if not (0.0 < shrink <= 1.0):
            raise TemplateError(f"shrink must be in (0, 1], got {shrink}")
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
        self.shrink = shrink
        self._templates = variants
        small = [half_size(t) for t in variants]
        coarse_ok = coarse_gate is not None and all(min(t.shape) >= MIN_TEMPLATE_PX for t in small)
        self._coarse = small if coarse_ok else []
        self._gate = coarse_gate if coarse_gate is not None else 0.0

    @classmethod
    def from_files(
        cls,
        paths: Sequence[Path],
        scales: Sequence[float] = (1.0,),
        coarse_gate: float | None = None,
        shrink: float = 1.0,
    ) -> TemplateDetector:
        return cls([read_gray(p) for p in paths], scales, coarse_gate, shrink)

    @property
    def max_size(self) -> tuple[int, int]:
        """`(width, height)` of the largest template, i.e. the smallest usable ROI."""
        return (
            max(t.shape[1] for t in self._templates),
            max(t.shape[0] for t in self._templates),
        )

    def check_fits(self, width: int, height: int) -> None:
        need_w, need_h = self.max_size
        width, height = round(width * self.shrink), round(height * self.shrink)
        if need_w > width or need_h > height:
            raise TemplateError(
                f"template {need_w}x{need_h} is larger than the ROI {width}x{height} px; "
                "recalibrate, or the video resolution differs from the one the template came from"
            )

    def score(self, frame: GrayFrame) -> float:
        if self._coarse:  # straight from the ROI to the coarse size: one resize, not two
            small = shrunk(frame, self.shrink * COARSE)
            fits = all(t.shape[0] <= small.shape[0] and t.shape[1] <= small.shape[1]
                       for t in self._coarse)  # fmt: skip
            if fits:
                rough = max(best_match(small, t) for t in self._coarse)
                if rough < self._gate:
                    return max(0.0, rough)
        frame = shrunk(frame, self.shrink)
        for tpl in self._templates:
            if tpl.shape[0] > frame.shape[0] or tpl.shape[1] > frame.shape[1]:
                raise TemplateError(
                    f"template {tpl.shape[::-1]} larger than frame {frame.shape[::-1]}"
                )
        best = max(best_match(frame, t) for t in self._templates)
        return min(max(0.0, best), 1.0)


def size_factor(frame_height: int, template_resolution: tuple[int, int] | None) -> float:
    """How much smaller (or larger) the HUD is in this frame than where the templates were cut.

    The HUD scales with the screen height, so a 1080p recording of a 1440p game needs the
    templates at 0.75. Without a known template resolution nothing is rescaled.
    """
    if not template_resolution:
        return 1.0
    return frame_height / template_resolution[1]


def work_shrink(factor: float) -> float:
    """How much smaller to match ROIs of a frame `factor` times the templates' screen size.

    Never more pixels than the templates' own screen: a larger frame is matched at that
    size (the templates stay as cut), a smaller one as it is.
    """
    return min(1.0, 1.0 / factor) if factor > 0 else 1.0


def coarse_gate(rule: DetectionConfig) -> float:
    """Half-size scores under this cannot be a full-size score at the rule's lowest bar."""
    return max(0.0, rule.uncertain_low - COARSE_MARGIN)


def detector_for(
    rule: DetectionConfig, frame_height: int, template_resolution: tuple[int, int] | None
) -> TemplateDetector:
    """The rule's templates at its scales, adjusted to this frame size."""
    factor = size_factor(frame_height, template_resolution)
    shrink = work_shrink(factor)
    scales = [s * factor * shrink for s in rule.scales]
    return TemplateDetector.from_files(rule.templates, scales, coarse_gate(rule), shrink)
