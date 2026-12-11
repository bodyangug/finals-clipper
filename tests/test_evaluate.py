from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from finals_clipper.__main__ import main
from finals_clipper.config import Roi
from finals_clipper.engine import EventEngine, EventRule
from finals_clipper.evaluate import (
    Setting,
    evaluate,
    find_reviews,
    load_reviewed,
    recommend,
    report,
    truth_of,
)
from finals_clipper.events import EventType, Timestamp
from finals_clipper.review.scan import find_events
from finals_clipper.review.store import (
    SCORES_FILE,
    SESSION_FILE,
    Candidate,
    CandidateEvent,
    MissedMark,
    ReviewSession,
    ScanSettings,
    Verdict,
    VideoMeta,
    review_dir_for,
    save_scores,
)

ELIM = EventType.ELIMINATION
FPS = 10.0


def candidate(
    cid: int,
    span: tuple[float, float],
    events: list[float],
    verdict: Verdict | None,
    kills: int | None = None,
) -> Candidate:
    return Candidate(
        id=cid,
        start_s=span[0],
        end_s=span[1],
        events=[CandidateEvent(kind=ELIM, t=t, confidence=0.9) for t in events],
        peak_score=0.9,
        segment=f"{cid:03d}.mp4",
        verdict=verdict,
        kills=kills,
    )


def track() -> np.ndarray:
    """60 s at 10 fps: a kill at 10 s, a kill at 30 s whose score dips mid-popup,
    a lookalike popup at 45 s, a kill at 55 s the scan missed."""
    s = np.full(600, 0.3, dtype=np.float32)
    s[100:125] = 0.95
    s[300:310] = 0.95
    s[310:312] = 0.5  # the dip: a short cooldown counts this popup twice
    s[312:330] = 0.95
    s[450:475] = 0.66
    s[550:575] = 0.9
    return s


def write_review(root: Path, event: EventType = ELIM) -> Path:
    video = root / "match.mkv"
    session = ReviewSession(
        created_at=datetime(2026, 12, 11, 18, 0),
        video=VideoMeta(
            path=str(video), width=1920, height=1080, duration_s=60, fps=60, codec="h264"
        ),
        settings=ScanSettings(
            event=event,
            roi=Roi(x=0.3, y=0.62, w=0.26, h=0.12),
            region_px=(576, 670, 1075, 799),
            templates=["templates/elimination_light.png"],
            candidate_threshold=0.6,
            working_threshold=0.82,
            consecutive_frames=2,
            cooldown_s=1.2,
            fps=FPS,
            pre_roll_s=4,
            post_roll_s=4,
            max_extension_s=10,
        ),
        candidates=[
            candidate(1, (6, 14), [10.0], Verdict.CONFIRMED),
            candidate(2, (26, 37), [30.0, 31.2], Verdict.REJECTED, kills=1),
            candidate(3, (41, 49), [45.0], Verdict.REJECTED, kills=0),
        ],
        missed=[MissedMark(t=55.0, kind=event)],
    )
    review_dir = review_dir_for(video, event)
    review_dir.mkdir(parents=True)
    session.save(review_dir / SESSION_FILE)
    save_scores(review_dir / SCORES_FILE, track())
    return review_dir


def test_truth_of() -> None:
    assert truth_of(candidate(1, (0, 5), [1, 2], Verdict.CONFIRMED)) == 2
    assert truth_of(candidate(1, (0, 5), [1, 2], Verdict.CONFIRMED, kills=1)) == 1
    assert truth_of(candidate(1, (0, 5), [1, 2], Verdict.REJECTED)) == 0
    assert truth_of(candidate(1, (0, 5), [1, 2], Verdict.REJECTED, kills=3)) == 3
    assert truth_of(candidate(1, (0, 5), [1], Verdict.SPECTATING, kills=1)) is None
    assert truth_of(candidate(1, (0, 5), [1], None)) is None


def test_load_turns_reviews_into_groups(tmp_path: Path) -> None:
    reviewed = load_reviewed(write_review(tmp_path))
    assert [(g.label, g.truth) for g in reviewed.groups] == [
        ("#1", 1),
        ("#2", 1),
        ("#3", 0),
        ("missed 0:55.0", 1),
    ]


def test_replay_against_the_review(tmp_path: Path) -> None:
    reviews = [load_reviewed(write_review(tmp_path))]

    good = evaluate(reviews, Setting(0.8, 2, 4.0))
    assert (good.groups, good.truth, good.found, good.exact, good.errors) == (4, 3, 3, 4, 0)

    short_cooldown = evaluate(reviews, Setting(0.8, 2, 1.0))
    assert (short_cooldown.over, short_cooldown.under) == (1, 0)
    assert short_cooldown.mismatches == [("match.mkv", "#2", 2, 1)]

    low = evaluate(reviews, Setting(0.6, 2, 4.0))
    assert low.mismatches == [("match.mkv", "#3", 1, 0)]  # the lookalike

    high = evaluate(reviews, Setting(0.92, 2, 4.0))  # above the missed kill's 0.9
    assert high.mismatches == [("match.mkv", "missed 0:55.0", 0, 1)]


def test_recommend_takes_the_middle_of_the_widest_good_range(tmp_path: Path) -> None:
    reviews = [load_reviewed(write_review(tmp_path))]
    grid = [
        Setting(t, f, c) for t in (0.6, 0.7, 0.8, 0.85, 0.9, 0.95) for f in (2,) for c in (1.0, 4.0)
    ]
    rec = recommend([evaluate(reviews, s) for s in grid], current=None)
    assert rec.best.errors == 0
    # 0.6 lets the lookalike in; from 0.9 the missed kill (score 0.9 as float32) drops out
    assert rec.threshold_range == (0.7, 0.85)
    assert rec.best.setting == Setting(0.8, 2, 4.0)
    assert [o.errors for o in rec.by_threshold] == [1, 0, 0, 0, 1, 3]


def test_report_mentions_config_and_recommendation(tmp_path: Path) -> None:
    text = report([load_reviewed(write_review(tmp_path))], config=None)
    assert text.startswith("elimination: 1 recording(s), 4 reviewed stretches, 3 real events")
    assert "recommended:" in text


def test_find_reviews_by_recording_or_folder(tmp_path: Path) -> None:
    elim = write_review(tmp_path, ELIM)
    write_review(tmp_path, EventType.ASSIST)
    by_video = find_reviews([tmp_path / "match.mkv"], None)
    assert set(by_video) == {ELIM, EventType.ASSIST}
    (tmp_path / "match.mkv").write_bytes(b"")
    assert set(find_reviews([tmp_path / "match.mkv"], EventType.ASSIST)) == {EventType.ASSIST}
    assert set(find_reviews([elim], None)) == {ELIM}
    with pytest.raises(ValueError, match="no reviews"):
        find_reviews([elim], EventType.DEATH)
    with pytest.raises(ValueError, match="neither"):
        find_reviews([tmp_path / "nothing"], None)


def test_cli_eval(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    review_dir = write_review(tmp_path)
    assert main(["--config", str(tmp_path / "missing.toml"), "eval", str(review_dir)]) == 0
    out = capsys.readouterr().out
    assert "elimination:" in out and "recommended:" in out


def naive_events(scores: np.ndarray, rule: EventRule) -> list[tuple[float, float]]:
    engine = EventEngine({ELIM: rule}, max_frame_gap_s=max(0.5, 3.0 / FPS))
    out = []
    for i, score in enumerate(scores.tolist()):
        at = Timestamp(mono=i / FPS, wall=datetime(2026, 1, 1))
        out += [(e.at.mono, e.confidence) for e in engine.feed(at, {ELIM: score})]
    return out


@pytest.mark.parametrize("seed", range(5))
def test_find_events_skipping_quiet_frames_changes_nothing(seed: int) -> None:
    rng = np.random.default_rng(seed)
    scores = rng.random(3000).astype(np.float32)
    scores[rng.random(3000) < 0.7] *= 0.5  # mostly quiet, with bursts
    for rule in (EventRule(0.6, 2, 1.0), EventRule(0.8, 1, 4.0), EventRule(0.5, 3, 0.0)):
        fast = find_events(scores, FPS, rule, ELIM, datetime(2026, 1, 1))
        assert [e.at.mono for e in fast] == [t for t, _ in naive_events(scores, rule)]
