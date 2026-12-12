"""The match detector: the loadout key labels' edges, bottom right, at any size."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from finals_clipper.detectors.match_hud import FROM_BOTTOM, FROM_RIGHT, MatchHud

TEMPLATE = Path(__file__).parent.parent / "templates" / "match_hud.png"


def scene(width: int, height: int, seed: int = 1) -> np.ndarray:
    """A textured background, like a map: plenty of edges of its own."""
    rng = np.random.default_rng(seed)
    noise = rng.integers(0, 255, (height // 8, width // 8), dtype=np.uint8)
    return cv2.resize(noise, (width, height), interpolation=cv2.INTER_CUBIC)


def with_hud(frame: np.ndarray, hud: MatchHud) -> np.ndarray:
    """Draw the labels' outlines where the game puts them, scaled to the frame's height."""
    height, width = frame.shape
    k = height / 1440
    th, tw = hud.edges.shape
    mask = cv2.resize(hud.edges.astype(np.uint8) * 255, (round(tw * k), round(th * k)))
    x0, y0 = round(width - FROM_RIGHT * k), round(height - FROM_BOTTOM * k)
    out = frame.copy()
    region = out[y0 : y0 + mask.shape[0], x0 : x0 + mask.shape[1]]
    region[mask > 0] = 235
    return out


@pytest.mark.parametrize("size", [(2560, 1440), (1920, 1080), (3440, 1440)])
def test_the_hud_is_found_at_any_size_and_nothing_without_it(size: tuple[int, int]) -> None:
    hud = MatchHud.from_file(TEMPLATE, threshold=0.6)
    for seed in range(3):
        empty = scene(*size, seed=seed)
        assert hud.score(empty) < 0.35  # a busy map; in matches the HUD scores 0.7-1.0
        assert hud.in_match(with_hud(empty, hud))


def test_a_colour_frame_with_alpha_and_a_tiny_one_are_fine() -> None:
    hud = MatchHud.from_file(TEMPLATE, threshold=0.6)
    frame = with_hud(scene(2560, 1440), hud)
    bgra = np.asarray(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGRA), np.uint8)
    assert hud.in_match(bgra)
    assert hud.score(np.zeros((20, 30), np.uint8)) == 0.0


def test_a_template_without_edges_is_refused() -> None:
    with pytest.raises(ValueError, match="no edges"):
        MatchHud(np.zeros((10, 10), bool), 0.6)
