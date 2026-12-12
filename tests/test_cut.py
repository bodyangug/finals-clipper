"""Clips from a reviewed recording: which events the answers keep, and cutting them."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from test_review import make_session

from finals_clipper.config import AppConfig
from finals_clipper.events import EventType
from finals_clipper.media import VideoInfo
from finals_clipper.process import ClipSidecar, read_sidecars
from finals_clipper.review import cut
from finals_clipper.review.cut import (
    NotReviewedError,
    candidate_times,
    cut_reviewed,
    load_reviewed,
    reviewed_events,
)
from finals_clipper.review.library import Library
from finals_clipper.review.store import (
    SESSION_FILE,
    Candidate,
    CandidateEvent,
    MissedMark,
    ReviewSession,
    Verdict,
    review_dir_for,
)

ELIM, ASSIST = EventType.ELIMINATION, EventType.ASSIST
WHEN = datetime(2026, 12, 11, 22, 0, 0)
LATER = 4e9


def moment(
    events: list[tuple[float, float, bool]],
    verdict: Verdict | None = None,
    kills: int | None = None,
) -> Candidate:
    """`events`: (time, confidence, seen while dead)."""
    return Candidate(
        id=1,
        start_s=events[0][0] - 8,
        end_s=events[-1][0] + 4,
        events=[CandidateEvent(kind=ELIM, t=t, confidence=c, dead=d) for t, c, d in events],
        peak_score=0.9,
        verdict=verdict,
        kills=kills,
    )


THREE = [(20.0, 0.95, False), (22.0, 0.7, False), (24.0, 0.99, True)]


@pytest.mark.parametrize(
    ("verdict", "kills", "times"),
    [
        (Verdict.CONFIRMED, None, [20.0, 22.0, 24.0]),  # as found, the dead one included
        (Verdict.REJECTED, None, []),
        (Verdict.REJECTED, 0, []),
        (Verdict.SPECTATING, None, []),
        (Verdict.SPECTATING, 2, []),  # not the player's, whatever the count says
        (Verdict.REJECTED, 2, [20.0, 22.0]),  # the one seen while dead goes first
        (Verdict.REJECTED, 1, [20.0]),  # then the least sure
        (None, 1, [20.0]),  # a count alone is an answer
        (Verdict.REJECTED, 5, [20.0, 22.0, 24.0, 24.0, 24.0]),  # more: at the last event
    ],
)
def test_candidate_times_follow_the_answer(
    verdict: Verdict | None, kills: int | None, times: list[float]
) -> None:
    assert [t for t, _ in candidate_times(moment(THREE, verdict, kills))] == times


def test_added_events_count_as_sure() -> None:
    got = candidate_times(moment([(20.0, 0.7, False)], Verdict.REJECTED, 2))
    assert got == [(20.0, 0.7), (20.0, 1.0)]


def write(video: Path, kind: EventType, candidates: list[Candidate], missed: list[float]) -> None:
    session = make_session(video, candidates=0)
    session.settings.event = kind
    session.candidates = candidates
    session.missed = [MissedMark(t=t, kind=kind) for t in missed]
    folder = review_dir_for(video, kind)
    folder.mkdir(exist_ok=True)
    session.save(folder / SESSION_FILE)


def two_kinds_config(out: Path) -> AppConfig:
    roi = {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.1}
    rule = {"templates": ["t.png"], "threshold": 0.8}
    return AppConfig.model_validate(
        {
            "clip": {"output_dir": str(out), "pre_roll_s": 5, "post_roll_s": 2},
            "capture": {"roi": {"elimination": roi, "assist": roi}},
            "detection": {"elimination": rule, "assist": rule},
        }
    )


def test_load_reviewed_needs_a_scan_and_every_answer(tmp_path: Path) -> None:
    video = tmp_path / "match.mkv"
    video.write_bytes(b"x")
    config = two_kinds_config(tmp_path / "clips")
    with pytest.raises(NotReviewedError, match="not scanned"):
        load_reviewed(video, config)
    write(video, ELIM, [moment([(10.0, 0.9, False)], Verdict.CONFIRMED)], [])
    write(video, ASSIST, [moment([(30.0, 0.9, False)])], [])
    with pytest.raises(NotReviewedError, match="1 moment"):
        load_reviewed(video, config)
    write(video, ASSIST, [moment([(30.0, 0.9, False)], kills=0)], [])
    assert set(load_reviewed(video, config)) == {ELIM, ASSIST}


def test_reviewed_events_mix_kinds_and_missed_marks(tmp_path: Path) -> None:
    video = tmp_path / "match.mkv"
    elim = make_session(video, candidates=0)
    elim.candidates = [moment([(10.0, 0.9, False)], Verdict.CONFIRMED)]
    elim.missed = [MissedMark(t=40.0)]
    assist = make_session(video, candidates=0)
    assist.candidates = [moment([(10.0, 0.8, False)], Verdict.CONFIRMED)]
    events = reviewed_events({ELIM: elim, ASSIST: assist}, WHEN)
    assert [(e.kind, e.at.mono) for e in events] == [(ELIM, 10.0), (ASSIST, 10.0), (ELIM, 40.0)]
    assert events[-1].confidence == 1.0
    assert events[0].at.wall == datetime(2026, 12, 11, 22, 0, 10)


def fake_cutter(src: Path, dest: Path, start: float, end: float) -> float:
    dest.write_bytes(f"{src.name} {start}-{end}".encode())
    return start


@pytest.fixture
def recording(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cut, "probe", lambda path, **_: VideoInfo(1280, 720, 120.0, 30.0, "h264"))
    video = tmp_path / "video" / "2026-12-11 22-00-00.mkv"
    video.parent.mkdir()
    video.write_bytes(b"recording")
    return video


def clip_names(out: Path) -> list[str]:
    return sorted(s.clip for _, s in read_sidecars(out))


def test_cut_by_answers_and_never_twice(recording: Path, tmp_path: Path) -> None:
    out = tmp_path / "clips"
    config = two_kinds_config(out)
    kills = [
        moment([(10.0, 0.9, False), (12.0, 0.9, False)], Verdict.CONFIRMED),
        moment([(50.0, 0.9, False)], Verdict.REJECTED),  # nothing happened
        moment([(70.0, 0.9, True)], Verdict.SPECTATING),  # a teammate's
        moment([(90.0, 0.9, False)], Verdict.REJECTED, kills=3),  # a triple, seen as one
    ]
    write(recording, ELIM, kills, missed=[30.0])
    write(recording, ASSIST, [moment([(11.0, 0.8, False)], Verdict.CONFIRMED)], [])

    first = cut_reviewed(recording, config, now=lambda: WHEN, cutter=fake_cutter)
    assert [(r.planned.start_s, r.planned.counts) for r in first] == [
        (5.0, {ELIM: 2, ASSIST: 1}),
        (25.0, {ELIM: 1}),
        (85.0, {ELIM: 3}),
    ]
    assert not any(r.skipped for r in first)
    # Named after the first kill; a clip with kills is a kill clip even with an assist in it.
    assert clip_names(out) == [
        "22-00-10_elim-x2.mp4",
        "22-00-30_elim-x1.mp4",
        "22-01-30_elim-x3.mp4",
    ]
    sidecars = {s.planned_start_s: s for _, s in read_sidecars(out)}
    assert sidecars[85.0].counts == {ELIM: 3} and sidecars[85.0].source == str(recording)

    again = cut_reviewed(recording, config, now=lambda: WHEN, cutter=fake_cutter)
    assert all(r.skipped for r in again)
    assert len(list(read_sidecars(out))) == 3

    # The reviewer changes their mind on the triple: it was a double.
    kills[3].kills = 2
    write(recording, ELIM, kills, missed=[30.0])
    third = cut_reviewed(recording, config, now=lambda: WHEN, cutter=fake_cutter)
    changed = [r for r in third if not r.skipped]
    assert len(changed) == 1 and changed[0].replaced is not None
    assert not changed[0].replaced.exists()
    assert sorted(s.counts[ELIM] for _, s in read_sidecars(out)) == [1, 2, 2]
    assert len(list(out.rglob("*.mp4"))) + len(list(out.rglob("*.mkv"))) == 3


def test_a_clip_whose_start_moved_replaces_the_old_one(recording: Path, tmp_path: Path) -> None:
    out = tmp_path / "clips"
    config = two_kinds_config(out)
    kills = [moment([(50.0, 0.9, False)], Verdict.CONFIRMED)]
    far = moment([(100.0, 0.9, False)], Verdict.CONFIRMED)
    write(recording, ELIM, [*kills, far], [])
    write(recording, ASSIST, [], [])
    cut_reviewed(recording, config, now=lambda: WHEN, cutter=fake_cutter)
    assert clip_names(out) == ["22-00-50_elim-x1.mp4", "22-01-40_elim-x1.mp4"]

    # A missed kill 4 s earlier moves the clip's start; the far clip is left as it was.
    write(recording, ELIM, [*kills, far], missed=[46.0])
    moved = cut_reviewed(recording, config, now=lambda: WHEN, cutter=fake_cutter)
    assert [r.planned.counts for r in moved] == [{ELIM: 2}, {ELIM: 1}]
    assert moved[0].replaced is not None and not moved[0].replaced.exists()
    assert moved[1].skipped
    assert clip_names(out) == ["22-00-46_elim-x2.mp4", "22-01-40_elim-x1.mp4"]
    assert len(list(read_sidecars(out))) == 2


def test_library_cuts_a_reviewed_recording_and_lists_its_clips(
    recording: Path, tmp_path: Path
) -> None:
    out = tmp_path / "clips"
    config = two_kinds_config(out)
    lib = Library(
        [recording.parent],
        lambda: config,
        prober=lambda p, **_: VideoInfo(1280, 720, 120.0, 30.0, "h264"),
        clock=lambda: LATER,
        cutter=lambda path, cfg, **kw: cut_reviewed(path, cfg, cutter=fake_cutter, **kw),
    )
    with pytest.raises(ValueError, match="not scanned"):
        lib.start(recording, "clips")
    write(recording, ELIM, [moment([(10.0, 0.9, False)])], [])
    with pytest.raises(ValueError, match="not reviewed"):
        lib.start(recording, "clips")
    assert lib.clips(recording) == []

    write(recording, ELIM, [moment([(10.0, 0.9, False)], Verdict.CONFIRMED)], [60.0])
    # A clip of another recording in the same folder is not this recording's.
    other = out / "other.mp4"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"x")
    ClipSidecar(
        clip=other.name, created_at=WHEN, recorded_at=WHEN, score=10, counts={ELIM: 1},
        source=str(tmp_path / "elsewhere.mkv"), source_start_s=0, source_end_s=5,
        planned_start_s=0, events=[],
    ).save(other.with_suffix(".json"))  # fmt: skip

    lib.start(recording, "clips")
    lib.wait()
    job = lib.job(recording)
    assert job is not None and job["state"] == "done", job
    assert job["result"] == {"planned": 2, "cut": 2, "kept": 0, "replaced": 0}
    clips = lib.clips(recording)
    assert [(c["start_s"], c["counts"]) for c in clips] == [
        (5.0, {"elimination": 1}),
        (55.0, {"elimination": 1}),
    ]
    [tile] = lib.listing()
    assert tile["clips"] == 2  # the other recording's clip is not counted
    file = clips[0]["file"]
    assert lib.clip_file(recording, file) == out / file
    sidecar = Path(file).with_suffix(".json").as_posix()
    for bad in ("other.mp4", "../video/" + recording.name, sidecar, "/" + file):
        with pytest.raises(KeyError):
            lib.clip_file(recording, bad)

    lib.start(recording, "clips")
    lib.wait()
    again = lib.job(recording)
    assert again is not None and again["result"] == {
        "planned": 2,
        "cut": 0,
        "kept": 2,
        "replaced": 0,
    }


def test_answers_with_nothing_to_cut(recording: Path, tmp_path: Path) -> None:
    out = tmp_path / "clips"
    write(recording, ELIM, [moment([(10.0, 0.9, False)], Verdict.REJECTED)], [])
    assert cut_reviewed(recording, two_kinds_config(out), cutter=fake_cutter) == []
    assert not out.exists() or not any(out.iterdir())


def test_session_on_disk_is_left_alone(recording: Path, tmp_path: Path) -> None:
    write(recording, ELIM, [moment([(10.0, 0.9, False)], Verdict.CONFIRMED)], [])
    file = review_dir_for(recording, ELIM) / SESSION_FILE
    before = file.read_bytes()
    cut_reviewed(recording, two_kinds_config(tmp_path / "clips"), cutter=fake_cutter)
    assert file.read_bytes() == before
    assert ReviewSession.load(file).candidates[0].verdict is Verdict.CONFIRMED
