from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from finals_clipper.detectors.score_row import ScoreRow, yellowness
from finals_clipper.events import EventType

ELIM, ASSIST, REVIVE = EventType.ELIMINATION, EventType.ASSIST, EventType.REVIVE
YELLOW, WHITE = (0, 220, 255), (245, 245, 245)  # BGR


def scene(height: int, word: str | None, color: tuple[int, int, int], seed: int = 0) -> np.ndarray:
    """A bright, noisy background (snow, concrete) with the popup's row word on it."""
    rng = np.random.default_rng(seed)
    width = height * 16 // 9 * 26 // 100
    img = rng.integers(150, 235, (height * 12 // 100, width, 3), dtype=np.uint8)
    if word:
        scale = height / 1440
        cv2.putText(
            img, word, (int(40 * scale), int(80 * scale)), cv2.FONT_HERSHEY_DUPLEX,
            1.1 * scale, color, max(1, round(3 * scale)),
        )  # fmt: skip
    return img


def row_template(word: str) -> np.ndarray:
    tpl = yellowness(scene(1440, word, YELLOW)[50:92, 30 : 40 + 23 * len(word)])
    return np.asarray(tpl, np.uint8)


@pytest.fixture
def rows() -> ScoreRow:
    templates = {ELIM: row_template("ELIMINATION"), ASSIST: row_template("ASSIST")}
    return ScoreRow(templates, threshold=0.65, template_resolution=(2560, 1440))


def test_yellowness_is_high_for_yellow_and_low_for_white_and_grey() -> None:
    px = np.array([[YELLOW, WHITE, (128, 128, 128), (0, 0, 0)]], np.uint8)
    assert yellowness(px).tolist() == [[220, 0, 0, 0]]


@pytest.mark.parametrize("height", [1440, 1080])
def test_own_row_is_seen_and_a_teammates_popup_is_not(rows: ScoreRow, height: int) -> None:
    assert rows.score(scene(height, "ELIMINATION", YELLOW, seed=3), ELIM, height) > 0.8
    assert rows.score(scene(height, "ASSIST", YELLOW, seed=4), ASSIST, height) > 0.8
    # No row at all, or white text (the popup header) on the bright background.
    assert rows.score(scene(height, None, YELLOW), ELIM, height) < 0.5
    assert rows.score(scene(height, "ELIMINATION", WHITE), ELIM, height) < 0.5


def test_seen_looks_at_frames_after_the_popup_appears(rows: ScoreRow) -> None:
    asked: list[float] = []

    def read(t: float) -> np.ndarray:
        asked.append(round(t, 1))
        return scene(1440, "ASSIST" if t > 10.5 else None, YELLOW)  # slides in late

    assert rows.seen(read, ASSIST, 10.0, 1440)
    assert asked == [10.3, 10.8]  # stops at the first frame that shows it
    assert not rows.seen(read, REVIVE, 10.0, 1440)  # no row template: never own while dead
    assert not rows.seen(lambda t: scene(1440, None, YELLOW), ELIM, 10.0, 1440)


def test_from_files_refuses_a_missing_template(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="score-row template"):
        ScoreRow.from_files({ELIM: tmp_path / "missing.png"}, 0.65)
