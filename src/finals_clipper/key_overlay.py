"""The key overlay: the left of a keyboard and a mouse, the held ones lit, drawn over a clip.

A picture per state (which keys are held) is drawn once with Pillow, at twice the size and
scaled down for smooth corners; a clip's frames are those pictures in time, fed raw to
ffmpeg as a second input and laid over the video.
"""

from __future__ import annotations

import functools
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageFont

from finals_clipper.input_log import ROWS, held_at

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from finals_clipper.input_log import Change

HEIGHT_SHARE = 0.18  # of the video's height
MARGIN_SHARE = 0.03
GAP = 0.12  # between keys, in key units
PAD = 0.3  # around them
MOUSE_W = 2.7
SUPER = 2  # drawn this much bigger, then scaled down

PANEL = (10, 12, 16, 215)  # dense enough that the game does not shimmer through
KEY_UP = (255, 255, 255, 30)
KEY_LINE = (255, 255, 255, 150)
TEXT_UP = (235, 238, 243, 235)
KEY_DOWN = (245, 184, 61, 240)  # the app's accent
TEXT_DOWN = (26, 20, 7, 255)
MOUSE_UP = (24, 27, 34, 220)  # the mouse's buttons on its body: darker than a key
MOUSE_PARTS = {"MMB", "M4", "M5"}
FONTS = ("seguisb.ttf", "segoeuib.ttf", "arialbd.ttf")


@dataclass(frozen=True, slots=True)
class Box:
    name: str
    x: float
    y: float
    w: float
    h: float
    label: str = ""
    round: float = 0.18  # corner radius, in key units


def layout() -> tuple[list[Box], float, float]:
    """Every key and mouse button in key units; the panel's width and height."""
    boxes: list[Box] = []
    y = PAD
    keyboard_w = 0.0
    for row in ROWS:
        x = PAD
        for key in row:
            boxes.append(Box(key.name, x, y, key.width, 1.0, key.name))
            x += key.width + GAP
        keyboard_w = max(keyboard_w, x - GAP)
        y += 1.0 + GAP
    height = y - GAP + PAD
    # The mouse: one body; two buttons on its top, the wheel between them, two side
    # buttons on its left edge.
    mx, top = keyboard_w + GAP * 3, PAD
    body_h = height - 2 * PAD
    inset = 0.14
    half = (MOUSE_W - 2 * inset - GAP) / 2
    buttons_h = body_h * 0.44
    side_h = body_h * 0.15
    boxes += [
        Box("mouse", mx, top, MOUSE_W, body_h, round=1.1),
        Box("LMB", mx + inset, top + inset, half, buttons_h, round=0.9),
        Box("RMB", mx + inset + half + GAP, top + inset, half, buttons_h, round=0.9),
        Box("MMB", mx + MOUSE_W / 2 - 0.15, top + inset + buttons_h * 0.2, 0.3, buttons_h * 0.5,
            round=0.15),
        Box("M5", mx - 0.1, top + body_h * 0.52, 0.3, side_h, round=0.12),
        Box("M4", mx - 0.1, top + body_h * 0.52 + side_h + GAP, 0.3, side_h, round=0.12),
    ]  # fmt: skip
    return boxes, mx + MOUSE_W + PAD, height


@functools.cache
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in FONTS:
        path = Path("C:/Windows/Fonts") / name
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size)


class KeyOverlay:
    """Pictures of the overlay `height` pixels high, one per set of held keys."""

    def __init__(self, height: int) -> None:
        self.boxes, width_u, height_u = layout()
        self.unit = height / height_u
        self.size = (math.ceil(width_u * self.unit) // 2 * 2, height // 2 * 2)
        self._cache: dict[frozenset[str], bytes] = {}

    def image(self, held: frozenset[str]) -> Image.Image:
        u = self.unit * SUPER
        w, h = self.size[0] * SUPER, self.size[1] * SUPER
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=0.45 * u, fill=PANEL)
        line = max(1, round(0.06 * u))
        font = _font(max(8, round(0.36 * u)))
        small = _font(max(7, round(0.28 * u)))
        for box in self.boxes:  # the mouse's body first: its buttons are drawn over it
            down = box.name in held
            rect = (box.x * u, box.y * u, (box.x + box.w) * u, (box.y + box.h) * u)
            fill = KEY_DOWN if down else (MOUSE_UP if box.name in MOUSE_PARTS else KEY_UP)
            draw.rounded_rectangle(
                rect, radius=box.round * u, fill=fill, outline=KEY_LINE, width=line
            )
            if box.label:
                f = small if len(box.label) > 1 else font
                cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
                draw.text(
                    (cx, cy), box.label, font=f, fill=TEXT_DOWN if down else TEXT_UP, anchor="mm"
                )
        return img.resize(self.size, Image.Resampling.LANCZOS)

    def rgba(self, held: frozenset[str]) -> bytes:
        """The picture's raw RGBA bytes (cached: a clip has few different states)."""
        if held not in self._cache:
            self._cache[held] = self.image(held).tobytes()
        return self._cache[held]


def placement(video: tuple[int, int], size: tuple[int, int], where: str) -> tuple[int, int]:
    """Where the overlay's top left goes on a `video` (width, height) frame."""
    margin = round(video[1] * MARGIN_SHARE)
    x = margin if where.endswith("left") else video[0] - size[0] - margin
    if where.startswith("top"):
        y = margin
    elif where.startswith("middle"):  # a bit below the middle: under the score, over the team
        y = round(video[1] * 0.58 - size[1] / 2)
    else:
        y = video[1] - size[1] - margin
    return max(0, x), max(0, y)


def frames(
    changes: Sequence[Change], duration_s: float, fps: float, overlay: KeyOverlay
) -> Iterator[bytes]:
    """The overlay's frames for a clip of `duration_s` at `fps` (one spare at the end)."""
    count = math.ceil(duration_s * fps) + 1
    for i in range(count):
        yield overlay.rgba(held_at(changes, i / fps))


def _css(rgba: tuple[int, int, int, int]) -> str:
    r, g, b, a = rgba
    return f"rgba({r},{g},{b},{a / 255:.3f})"


def drawing() -> dict[str, object]:
    """The overlay for a page to draw itself over a playing clip: the same layout, colours
    and sizes (shares of the video's height) as the pictures laid on a Discord copy."""
    boxes, width, height = layout()
    return {
        "width": width,
        "height": height,
        "height_share": HEIGHT_SHARE,
        "margin_share": MARGIN_SHARE,
        "boxes": [
            {
                "name": b.name,
                "x": b.x,
                "y": b.y,
                "w": b.w,
                "h": b.h,
                "label": b.label,
                "round": b.round,
                "part": b.name in MOUSE_PARTS,
            }
            for b in boxes
        ],
        "colors": {
            "panel": _css(PANEL),
            "up": _css(KEY_UP),
            "line": _css(KEY_LINE),
            "text_up": _css(TEXT_UP),
            "down": _css(KEY_DOWN),
            "text_down": _css(TEXT_DOWN),
            "mouse_up": _css(MOUSE_UP),
        },
    }


def overlay_height(video_height: int) -> int:
    return max(60, round(video_height * HEIGHT_SHARE))
