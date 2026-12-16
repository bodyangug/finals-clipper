from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from finals_clipper.detectors.template import (
    TemplateDetector,
    TemplateError,
    detector_for,
    read_gray,
    size_factor,
    work_shrink,
)


def popup(size: tuple[int, int] = (60, 200)) -> np.ndarray:
    img = np.zeros(size, dtype=np.uint8)
    cv2.putText(img, "ELIM", (10, 45), cv2.FONT_HERSHEY_DUPLEX, 1.4, 255, 2)
    cv2.rectangle(img, (2, 2), (size[1] - 3, size[0] - 3), 180, 2)
    return img


def scene(with_popup: bool, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    frame = rng.integers(0, 120, size=(200, 400), dtype=np.uint8)
    if with_popup:
        frame[70:130, 100:300] = popup()
    return frame


def test_finds_the_template_and_ignores_noise() -> None:
    detector = TemplateDetector([popup()])
    assert detector.score(scene(True)) > 0.95
    assert detector.score(scene(False)) < 0.4


def test_best_of_several_templates() -> None:
    other = np.full((40, 40), 30, dtype=np.uint8)
    other[10:30, 10:30] = 220
    detector = TemplateDetector([other, popup()])
    assert detector.score(scene(True)) > 0.95


def test_flat_frame_scores_zero() -> None:
    detector = TemplateDetector([popup()])
    assert detector.score(np.zeros((200, 400), dtype=np.uint8)) == 0.0


def test_rejects_bad_templates() -> None:
    with pytest.raises(TemplateError):
        TemplateDetector([])
    with pytest.raises(TemplateError, match="flat"):
        TemplateDetector([np.full((10, 10), 7, dtype=np.uint8)])
    with pytest.raises(TemplateError, match="2-D"):
        TemplateDetector([np.zeros((10, 10, 3), dtype=np.uint8)])


def test_template_must_fit_the_roi() -> None:
    detector = TemplateDetector([popup()])
    assert detector.max_size == (200, 60)
    detector.check_fits(200, 60)
    with pytest.raises(TemplateError, match="larger than the ROI"):
        detector.check_fits(150, 60)
    with pytest.raises(TemplateError):
        detector.score(np.zeros((50, 50), dtype=np.uint8))


def test_read_gray_handles_unicode_paths(tmp_path: Path) -> None:
    path = tmp_path / "шаблон.png"
    ok, data = cv2.imencode(".png", popup())
    assert ok
    data.tofile(path)
    assert read_gray(path).shape == (60, 200)
    detector = TemplateDetector.from_files([path])
    assert detector.score(scene(True)) > 0.95
    with pytest.raises(TemplateError):
        read_gray(tmp_path / "missing.png")


def test_scales_find_a_smaller_popup() -> None:
    small = cv2.resize(popup(), None, fx=0.9, fy=0.9, interpolation=cv2.INTER_AREA)
    frame = np.random.default_rng(1).integers(0, 120, size=(200, 400), dtype=np.uint8)
    frame[70 : 70 + small.shape[0], 100 : 100 + small.shape[1]] = small
    assert TemplateDetector([popup()]).score(frame) < 0.8  # same template, wrong size
    detector = TemplateDetector([popup()], scales=[0.9, 1.0])
    assert detector.score(frame) > 0.95
    assert detector.scales == (0.9, 1.0)
    assert detector.max_size == (200, 60)  # the largest variant


def test_rejects_bad_scales() -> None:
    with pytest.raises(TemplateError, match="positive"):
        TemplateDetector([popup()], scales=[])
    with pytest.raises(TemplateError, match="positive"):
        TemplateDetector([popup()], scales=[0.0])
    with pytest.raises(TemplateError, match="only"):
        TemplateDetector([popup()], scales=[0.05])  # 10x3 px: too small to mean anything


def test_size_factor_follows_the_screen_height() -> None:
    assert size_factor(1080, (2560, 1440)) == 0.75
    assert size_factor(1440, (2560, 1440)) == 1.0
    assert size_factor(1080, None) == 1.0


def test_frames_above_the_templates_screen_are_matched_at_its_size(tmp_path: Path) -> None:
    assert work_shrink(1.5) == pytest.approx(2 / 3)  # 4K against 1440p templates
    assert work_shrink(0.75) == work_shrink(1.0) == 1.0  # 1080p and 1440p as they are
    path = tmp_path / "popup.png"
    ok, data = cv2.imencode(".png", popup())
    assert ok
    data.tofile(path)
    from finals_clipper.config import DetectionConfig

    rule = DetectionConfig(templates=[path], scales=[1.0], threshold=0.82, uncertain_low=0.7)
    big = detector_for(rule, 2160, (2560, 1440))
    assert big.shrink == pytest.approx(2 / 3) and big.max_size == (200, 60)  # templates as cut
    big.check_fits(300, 90)  # a 4K ROI is matched 2/3 the size
    with pytest.raises(TemplateError, match="larger than the ROI"):
        big.check_fits(290, 90)
    frame = np.asarray(cv2.resize(scene(True), (600, 300), interpolation=cv2.INTER_CUBIC), np.uint8)
    assert big.score(frame) > 0.95
    assert big.score(np.asarray(cv2.resize(scene(False), (600, 300)), np.uint8)) < 0.4  # 1.5x
    small = detector_for(rule, 1080, (2560, 1440))
    assert small.shrink == 1.0 and small.max_size == (150, 45)  # templates made smaller
    with pytest.raises(TemplateError, match="shrink"):
        TemplateDetector([popup()], shrink=1.5)


def test_coarse_to_fine_gives_the_full_size_score_wherever_it_can_matter() -> None:
    exact = TemplateDetector([popup()])
    gated = TemplateDetector([popup()], coarse_gate=0.5)
    popup_frame, noise = scene(True), scene(False)
    assert gated.score(popup_frame) == exact.score(popup_frame) > 0.95  # refined at full size
    rough = gated.score(noise)
    assert rough < 0.5 and exact.score(noise) < 0.5  # under the gate: the half-size score
    dim = (popup_frame * 0.4).astype(np.uint8)  # the popup, faded but still matching
    assert gated.score(dim) == exact.score(dim)
    assert gated.score(np.zeros((200, 400), dtype=np.uint8)) == 0.0


def test_coarse_gate_sits_under_the_rules_lowest_bar() -> None:
    from finals_clipper.config import DetectionConfig
    from finals_clipper.detectors.template import COARSE_MARGIN, coarse_gate

    rule = DetectionConfig(templates=[Path("t.png")], threshold=0.82, uncertain_low=0.78)
    assert coarse_gate(rule) == pytest.approx(0.78 - COARSE_MARGIN)
