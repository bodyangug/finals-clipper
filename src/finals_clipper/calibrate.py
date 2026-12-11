"""Cut a template and pick its search region (ROI) from a video frame or a screenshot.

Two OpenCV windows in a row: first drag the search region (where the popup can appear,
with some margin), then drag the template itself inside it. Space or Enter confirms,
C cancels. Taking the frame from the recording itself guarantees the template has the
same resolution as the video that will be scanned.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

import cv2
import numpy as np

from finals_clipper.config import Roi
from finals_clipper.media import BgrImage, extract_frame

if TYPE_CHECKING:
    from pathlib import Path

VIDEO_SUFFIXES = {".mkv", ".mp4", ".mov", ".flv", ".ts", ".webm", ".avi"}
MAX_DISPLAY = (1600, 900)  # keep the selection window on screen


class CalibrationCancelledError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Rect:
    x: int
    y: int
    w: int
    h: int


def parse_time(text: str) -> float:
    """`"10:21"`, `"1:02:03"` or `"621.5"` -> seconds."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or any(p == "" for p in parts):
        raise ValueError(f"bad time {text!r}; use SS, MM:SS or HH:MM:SS")
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    if seconds < 0:
        raise ValueError(f"bad time {text!r}")
    return seconds


def load_image(source: Path, at_s: float | None) -> BgrImage:
    if source.suffix.lower() in VIDEO_SUFFIXES:
        if at_s is None:
            raise ValueError("for a video, pass --at with the moment the popup is visible")
        return extract_frame(source, at_s)
    image = cv2.imdecode(np.fromfile(source, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"{source} is not an image")
    return np.asarray(image, dtype=np.uint8)


def rect_to_roi(rect: Rect, width: int, height: int) -> Roi:
    """Pixel rectangle -> fractions of the frame with 4 decimals.

    Rounded outwards (start down, end up), so the ROI never loses a pixel to rounding and a
    template cut from inside it always still fits.
    """
    q = 10_000
    x0 = math.floor(rect.x / width * q) / q
    y0 = math.floor(rect.y / height * q) / q
    x1 = min(1.0, math.ceil((rect.x + rect.w) / width * q) / q)
    y1 = min(1.0, math.ceil((rect.y + rect.h) / height * q) / q)
    return Roi(x=x0, y=y0, w=round(x1 - x0, 4), h=round(y1 - y0, 4))


def roi_toml(event: str, roi: Roi) -> str:
    return f"[capture.roi.{event}]\nx = {roi.x}\ny = {roi.y}\nw = {roi.w}\nh = {roi.h}\n"


def _select(title: str, image: BgrImage, hint: str) -> Rect:
    """`cv2.selectROI` on a downscaled copy if needed; returns full-resolution pixels."""
    h, w = image.shape[:2]
    upscale = 4.0 if min(h, w) < 200 else 1.0  # tiny crops are enlarged to be easy to select
    scale = min(upscale, MAX_DISPLAY[0] / w, MAX_DISPLAY[1] / h)
    shown = image
    if scale != 1.0:
        size = (max(1, round(w * scale)), max(1, round(h * scale)))
        interpolation = cv2.INTER_NEAREST if scale > 1 else cv2.INTER_AREA
        shown = np.asarray(cv2.resize(image, size, interpolation=interpolation), dtype=np.uint8)
    print(hint)
    x, y, rw, rh = cv2.selectROI(title, shown, showCrosshair=True, fromCenter=False)
    cv2.destroyWindow(title)
    if rw == 0 or rh == 0:
        raise CalibrationCancelledError
    return Rect(
        round(x / scale), round(y / scale), max(1, round(rw / scale)), max(1, round(rh / scale))
    )


def calibrate(source: Path, at_s: float | None, template_out: Path, event: str) -> Roi:
    image = load_image(source, at_s)
    height, width = image.shape[:2]
    try:
        region = _select(
            "1/2: search region (Enter = ok, C = cancel)",
            image,
            "Step 1: drag the area where the popup can appear, with a margin around it.",
        )
        crop = image[region.y : region.y + region.h, region.x : region.x + region.w]
        inner = _select(
            "2/2: template (Enter = ok, C = cancel)",
            crop,
            "Step 2: drag tightly around the stable part of the popup (icon or text).",
        )
    finally:
        cv2.destroyAllWindows()

    template = crop[inner.y : inner.y + inner.h, inner.x : inner.x + inner.w]
    gray = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY)
    if float(gray.std()) == 0.0:
        raise ValueError("the selected template is a flat colour; select the popup itself")
    template_out.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", template)
    if not ok:
        raise ValueError("could not encode the template as PNG")
    encoded.tofile(template_out)

    roi = rect_to_roi(region, width, height)
    meta = {
        "source": str(source),
        "at_s": at_s,
        "source_size": [width, height],
        "template_px": [inner.w, inner.h],
        "roi": roi.model_dump(),
    }
    template_out.with_suffix(".json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return roi
