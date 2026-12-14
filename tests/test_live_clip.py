from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from finals_clipper.config import AppConfig
from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.live_clip import LiveClipper
from finals_clipper.media import MediaError, VideoInfo
from finals_clipper.process import read_sidecars

ELIM, ASSIST = EventType.ELIMINATION, EventType.ASSIST
START = datetime(2026, 12, 13, 20, 0, 0)
BUFFER_S = 90.0


class Time:
    """The clipper's monotonic clock and wall clock, moving together."""

    def __init__(self) -> None:
        self.mono, self.wall = 1000.0, START

    def advance(self, s: float) -> None:
        self.mono += s
        self.wall += timedelta(seconds=s)


class FakeSaver:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.saved: list[Path] = []

    def save_replay(self) -> Path:
        path = self.folder / f"Replay {len(self.saved) + 1}.mkv"
        path.write_bytes(b"replay")
        self.saved.append(path)
        return path


def make(
    tmp_path: Path, **kw: Any
) -> tuple[LiveClipper, Time, FakeSaver, list[tuple[float, float]]]:
    config = AppConfig.model_validate({"clip": {"output_dir": str(tmp_path / "clips")}})
    now, saver = Time(), FakeSaver(tmp_path)
    cuts: list[tuple[float, float]] = []

    def cutter(src: Path, dest: Path, start_s: float, end_s: float) -> float:
        cuts.append((round(start_s, 2), round(end_s, 2)))
        dest.write_bytes(b"clip")
        return start_s - 0.4  # the keyframe before

    clipper = LiveClipper(
        config, saver, clock=lambda: now.mono, now=lambda: now.wall,
        prober=lambda p: VideoInfo(2560, 1440, BUFFER_S, 60.0, "h264"),
        cutter=cutter, background=False, **kw,
    )  # fmt: skip
    return clipper, now, saver, cuts


def event(kind: EventType, at: datetime) -> GameEvent:
    return GameEvent(kind=kind, at=Timestamp(mono=0.0, wall=at), confidence=0.95)


def test_a_double_kill_is_one_clip_cut_from_the_saved_buffer(tmp_path: Path) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    clipper.arm()
    first = now.wall
    now.advance(0.3)  # the detector reports a moment after the popup's first frame
    clipper.on_event(event(ELIM, first))
    now.advance(3.0)
    clipper.on_event(event(ELIM, first + timedelta(seconds=3)))
    now.advance(14.0)
    clipper.tick()
    assert saver.saved == []  # another kill could still join (merge gap 15 s)
    now.advance(1.5)
    clipper.tick()

    [replay] = saver.saved
    assert not replay.exists()  # the saved buffer is deleted once cut
    # Saved 18.8 s after the first kill: in the 90 s file it sits at 71.2 s, the second at 74.2.
    assert cuts == [(71.2 - 12, 74.2 + 4)]
    [(_path, sidecar)] = list(read_sidecars(tmp_path / "clips"))
    assert sidecar.clip == "20-00-00_elim-x2.mp4" and sidecar.counts == {ELIM: 2}
    assert [round(e.t_s, 1) for e in sidecar.events] == [12.4, 15.4]  # from the keyframe
    assert clipper.snapshot()["clips"] == 1


def test_match_end_saves_what_waits_and_events_outside_a_match_are_ignored(
    tmp_path: Path,
) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    clipper.on_event(event(ASSIST, now.wall))  # not armed: no match
    clipper.arm()
    clipper.on_event(event(ASSIST, now.wall))
    now.advance(1.0)
    clipper.disarm()  # the match ended 1 s after the assist: saved at once
    assert len(saver.saved) == 1 and len(cuts) == 1
    assert cuts[0][1] == pytest.approx(BUFFER_S)  # the clip ends where the buffer does

    clipper.arm()
    clipper.on_event(event(ASSIST, now.wall))
    clipper.disarm(flush=False)  # OBS went away: nothing to save from
    assert len(saver.saved) == 1


def test_dry_run_saves_nothing(tmp_path: Path) -> None:
    clipper, now, saver, _ = make(tmp_path, dry_run=True)
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(20)
    clipper.tick()
    assert saver.saved == []
    [entry] = clipper.snapshot()["saved"]
    assert entry["events"] == 1 and entry["clips"] == [] and entry["error"] is None


def test_a_buffer_that_cannot_be_cut_is_kept_whole(tmp_path: Path) -> None:
    clipper, now, _saver, _ = make(tmp_path)

    def broken(src: Path, dest: Path, start_s: float, end_s: float) -> float:
        raise MediaError("no keyframes")

    clipper._cutter = broken
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(20)
    clipper.tick()
    [entry] = clipper.snapshot()["saved"]
    assert entry["clips"] == ["Replay 1.mkv"]
    assert (tmp_path / "clips" / "2026-12-13" / "Replay 1.mkv").exists()


def test_a_saved_clip_chimes_and_a_dry_run_does_not(tmp_path: Path) -> None:
    chimes: list[str] = []
    clipper, now, _, _ = make(tmp_path, on_saved=lambda: chimes.append("ding"))
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    clipper.disarm()
    assert chimes == ["ding"]

    quiet, now, _, _ = make(tmp_path, dry_run=True, on_saved=lambda: chimes.append("dry"))
    quiet.arm()
    quiet.on_event(event(ELIM, now.wall))
    quiet.disarm()
    assert chimes == ["ding"]


def test_the_chime_is_a_short_wav() -> None:
    import io
    import wave

    from finals_clipper.sound import chime

    with wave.open(io.BytesIO(chime())) as wav:
        seconds = wav.getnframes() / wav.getframerate()
        assert wav.getnchannels() == 1 and 0.1 < seconds < 0.5
