from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from finals_clipper import notify
from finals_clipper.config import AppConfig
from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.input_log import InputRecorder
from finals_clipper.live_clip import LiveClipper, match_summary
from finals_clipper.media import MediaError, VideoInfo
from finals_clipper.obs import ObsError
from finals_clipper.process import read_sidecars

if TYPE_CHECKING:
    from collections.abc import Iterator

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
        self.last: Path | None = None  # by us or by OBS's hotkey

    def save_replay(self) -> Path:
        path = self.folder / f"Replay {len(self.saved) + 1}.mkv"
        path.write_bytes(b"replay")
        self.saved.append(path)
        self.last = path
        return path

    def hotkey(self, name: str) -> Path:
        """The player pressed OBS's save key."""
        path = self.folder / name
        path.write_bytes(b"replay")
        self.last = path
        return path

    def last_replay(self) -> Path | None:
        return self.last


@pytest.fixture
def shown() -> Iterator[list[tuple[str, str]]]:
    """Notifications the tray would show."""
    seen: list[tuple[str, str]] = []
    notify.set_sink(lambda title, text: seen.append((title, text)))
    yield seen
    notify.set_sink(None)


def make(
    tmp_path: Path, *, session: dict[str, Any] | None = None, **kw: Any
) -> tuple[LiveClipper, Time, FakeSaver, list[tuple[float, float]]]:
    config = AppConfig.model_validate(
        {"clip": {"output_dir": str(tmp_path / "clips")}, "session": session or {}}
    )
    now, saver = Time(), FakeSaver(tmp_path)
    cuts: list[tuple[float, float]] = []

    def cutter(src: Path, dest: Path, start_s: float, end_s: float) -> float:
        cuts.append((round(start_s, 2), round(end_s, 2)))
        dest.write_bytes(b"clip")
        return start_s - 0.4  # the keyframe before

    kw.setdefault("prober", lambda p: VideoInfo(2560, 1440, BUFFER_S, 60.0, "h264"))
    clipper = LiveClipper(
        config, saver, clock=lambda: now.mono, now=lambda: now.wall,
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


def test_a_hotkey_save_becomes_a_clip_of_its_last_seconds(
    tmp_path: Path, shown: list[tuple[str, str]]
) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    saver.hotkey("Replay old.mkv")  # from before the match: not this match's
    clipper.arm()
    clipper.check_hotkey()
    assert cuts == [] and (tmp_path / "Replay old.mkv").exists()

    pressed = saver.hotkey("Replay pressed.mkv")
    now.advance(1.0)
    clipper.tick()  # polls OBS once a second
    assert cuts == [(BUFFER_S - 30, BUFFER_S)]  # the last hotkey_s (30 s)
    assert not pressed.exists()  # cut, then deleted like our own saves
    [(_, sidecar)] = list(read_sidecars(tmp_path / "clips"))
    assert sidecar.counts == {EventType.MANUAL: 1} and sidecar.score == 30
    assert sidecar.clip.endswith("_manual-x1.mp4")
    assert shown == [("Клип сохранён", "по F8: последние 30 с")]
    clipper.check_hotkey()
    assert len(cuts) == 1  # the same save is not cut twice


def test_a_hotkey_save_just_before_ours_is_not_taken_for_it(tmp_path: Path) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(10)
    saver.hotkey("Replay pressed.mkv")  # pressed before the clipper polled
    now.advance(9.9)  # due now; no poll in between (the poll comes after due saves)
    clipper._last_poll = now.mono
    clipper.tick()
    assert len(cuts) == 2  # the player's clip first, then the kill's from our own save
    kinds = sorted(next(iter(s.counts)) for _, s in read_sidecars(tmp_path / "clips"))
    assert kinds == [ELIM, EventType.MANUAL]


def test_the_match_end_sums_up_its_clips(tmp_path: Path, shown: list[tuple[str, str]]) -> None:
    clipper, now, _, _ = make(tmp_path)
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(3)
    clipper.on_event(event(ELIM, now.wall))
    now.advance(20)
    clipper.tick()
    clipper.on_event(event(ASSIST, now.wall))
    now.advance(1)
    clipper.disarm()
    assert shown[-1] == ("Матч закончился", "2 клипа: 2 килла, 1 ассист")

    shown.clear()
    clipper.arm()
    clipper.disarm()
    assert shown == []  # no clips, nothing to say


def test_no_notifications_when_they_are_off(tmp_path: Path, shown: list[tuple[str, str]]) -> None:
    clipper, now, _, _ = make(tmp_path, session={"notify": False})
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(1)
    clipper.disarm()
    assert shown == []


def test_match_summary_forms() -> None:
    from collections import Counter

    assert match_summary(1, Counter({ELIM: 1})) == "1 клип: 1 килл"
    assert match_summary(5, Counter({EventType.REVIVE: 5})) == "5 клипов: 5 ревайвов"
    assert match_summary(21, Counter({ASSIST: 22})) == "21 клип: 22 ассиста"
    assert match_summary(2, Counter({ELIM: 1, EventType.MANUAL: 1})) == "2 клипа: 1 килл, кнопкой 1"


def test_a_long_match_without_events_is_reported(
    tmp_path: Path, shown: list[tuple[str, str]]
) -> None:
    clipper, now, _, _ = make(tmp_path)
    clipper.arm()
    now.advance(60)
    clipper.disarm()  # a short match (left early): nothing said
    assert shown == [] and clipper.quiet_matches == 0

    for n in (1, 2):
        clipper.arm()
        now.advance(600)
        clipper.disarm()
        assert clipper.quiet_matches == n
    assert shown[-1][0] == "Матч закончился: событий не найдено" and len(shown) == 2
    assert clipper.snapshot()["quiet_matches"] == 2

    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(600)
    clipper.disarm()
    assert clipper.quiet_matches == 0  # it sees the game after all


def test_the_keys_held_during_a_clip_go_into_its_sidecar(tmp_path: Path) -> None:
    held: set[str] = set()
    clock = Time()
    inputs = InputRecorder(
        lambda: True, read=lambda keys: set(held), clock=lambda: clock.wall.timestamp(),
        background=False,
    )  # fmt: skip
    clipper, now, _saver, _cuts = make(tmp_path, inputs=inputs)
    clock = now  # the recorder reads the clipper's wall clock
    clipper.arm()
    held.add("W")
    inputs.poll()  # W held long before the clip starts
    now.advance(20)
    first = now.wall
    held.add("LMB")
    inputs.poll()
    now.advance(0.25)
    held.discard("LMB")
    inputs.poll()
    clipper.on_event(event(ELIM, first))
    now.advance(16)
    clipper.tick()
    [(_path, sidecar)] = list(read_sidecars(tmp_path / "clips"))
    start = (first - sidecar.recorded_at).total_seconds()
    assert sidecar.inputs == [
        (0.0, "W", True), (round(start, 3), "LMB", True), (round(start + 0.25, 3), "LMB", False),
    ]  # fmt: skip


def test_without_the_keys_setting_a_sidecar_has_none(tmp_path: Path) -> None:
    clipper, now, _saver, _cuts = make(tmp_path)
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(20)
    clipper.tick()
    [(_path, sidecar)] = list(read_sidecars(tmp_path / "clips"))
    assert sidecar.inputs is None


def test_an_event_a_hair_out_of_order_still_joins_the_clip(tmp_path: Path) -> None:
    clipper, now, _saver, _cuts = make(tmp_path)
    clipper.arm()
    first = now.wall
    clipper.on_event(event(ELIM, first + timedelta(seconds=0.05)))
    clipper.on_event(event(ASSIST, first))  # its streak was shorter: reported second
    now.advance(20)
    clipper.tick()
    [(_path, sidecar)] = list(read_sidecars(tmp_path / "clips"))
    assert sidecar.counts == {ELIM: 1, ASSIST: 1}


def test_a_buffer_no_clip_fits_is_kept_whole_not_deleted(tmp_path: Path) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    clipper.arm()
    # Reported 200 s late: the moment is no longer in the 90 s buffer.
    clipper.on_event(event(ELIM, now.wall - timedelta(seconds=200)))
    now.advance(1)
    clipper.tick()
    [replay] = saver.saved
    assert cuts == [] and not replay.exists()
    assert list((tmp_path / "clips").rglob(replay.name))  # moved into the clips, whole


def test_a_save_of_ours_written_late_is_not_taken_for_a_press(tmp_path: Path) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    clipper.arm()
    real_save = saver.save_replay

    def slow() -> Path:
        real_save()  # OBS writes it, but answers too late
        raise ObsError("OBS did not save the replay buffer")

    saver.save_replay = slow  # type: ignore[method-assign]
    clipper.on_event(event(ELIM, now.wall))
    now.advance(20)
    clipper.tick()
    now.advance(2)
    clipper.tick()  # the hotkey poll now sees that file
    assert cuts == []  # no "saved with F8" clip for a key nobody pressed
    assert [bool(h.error) for h in clipper.history] == [True, False]  # failed, then kept
    [_kept] = (tmp_path / "clips").rglob("Replay 1.mkv")  # whole: its events are gone
    assert not (tmp_path / "Replay 1.mkv").exists()


def test_a_press_in_the_last_seconds_is_found_after_the_buffer_stops(
    tmp_path: Path, shown: list[tuple[str, str]]
) -> None:
    clipper, _now, saver, cuts = make(tmp_path, sleep=lambda s: None)
    saver.hotkey("Replay before.mkv")  # an earlier match's: left alone
    clipper.arm()
    clipper.disarm()  # the match ends; OBS has not reported the save yet
    saver.last = None  # and can no longer be asked: the buffer is stopped
    (tmp_path / "Replay pressed.mkv").write_bytes(b"replay")  # written after the stop
    (tmp_path / "2026-12-16 19-00-00.mkv").write_bytes(b"own recording")  # not a replay
    clipper.after_stop(tmp_path)
    assert cuts == [(BUFFER_S - 30, BUFFER_S)]
    assert not (tmp_path / "Replay pressed.mkv").exists()
    assert (tmp_path / "Replay before.mkv").exists()
    assert (tmp_path / "2026-12-16 19-00-00.mkv").exists()
    assert shown[-1] == ("Клип сохранён", "по F8: последние 30 с")
    clipper.after_stop(tmp_path)
    assert len(cuts) == 1  # once


def test_a_buffer_that_cannot_be_moved_is_moved_after_a_later_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = tmp_path / "logs" / "left-buffers.txt"
    clipper, now, saver, _cuts = make(
        tmp_path, left_list=left, prober=lambda p: (_ for _ in ()).throw(MediaError("bad"))
    )

    def full_disk(src: Path, dest: Path) -> Path:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr("finals_clipper.live_clip.move_clip", full_disk)
        clipper.arm()
        clipper.on_event(event(ELIM, now.wall))
        now.advance(20)
        clipper.tick()
    [replay] = saver.saved
    assert replay.exists() and left.read_text(encoding="utf-8") == f"{replay}\n"
    clipper.disarm()
    clipper.after_stop(None)  # the next match's end: there is room now
    assert not replay.exists() and not left.exists()
    assert list((tmp_path / "clips").rglob(replay.name))


def test_an_earlier_matchs_save_is_not_taken_for_a_press(tmp_path: Path) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(20)
    clipper.tick()  # our save of that kill
    clipper.disarm()
    [ours] = saver.saved
    ours.write_bytes(b"still there")  # say it was not deleted
    saver.last = None  # the next match: OBS's buffer is still starting, it names no save...
    clipper.arm()
    saver.last = ours  # ...then names the earlier match's save again
    now.advance(2)
    clipper.tick()
    assert len(cuts) == 1 and len(clipper.history) == 1  # no "saved with F8" from it


def test_a_save_from_before_the_app_started_is_not_taken_for_a_press(tmp_path: Path) -> None:
    clipper, now, saver, cuts = make(tmp_path)
    old = saver.hotkey("Replay earlier.mkv")
    saver.last = None  # a fresh app: OBS names no save while its buffer starts...
    clipper.arm()
    clipper._armed_epoch += 600  # the match began ten minutes after that save
    saver.last = old  # ...then the save of a match before the app started
    now.advance(2)
    clipper.tick()
    assert cuts == [] and clipper.history == []
    gone = tmp_path / "Replay deleted.mkv"  # ours from that match: cut and deleted
    saver.last = gone
    now.advance(2)
    clipper.tick()
    assert cuts == [] and clipper.history == []


def test_in_a_match_only_the_buffer_is_saved_the_clips_are_cut_after_it(
    tmp_path: Path, shown: list[tuple[str, str]]
) -> None:
    left = tmp_path / "logs" / "left-buffers.txt"
    clipper, now, saver, cuts = make(tmp_path, left_list=left, cut_after_match=True)
    clipper.arm()
    clipper.on_event(event(ELIM, now.wall))
    now.advance(20)
    clipper.tick()  # saved now (the buffer moves on), not cut
    [replay] = saver.saved
    assert cuts == [] and replay.exists()
    assert left.read_text(encoding="utf-8") == f"{replay}\n"  # a crash keeps it
    snap = clipper.snapshot()
    assert snap["to_cut"] == 1 and snap["saved"][-1]["deferred"] is True
    pressed = saver.hotkey("Replay pressed.mkv")  # F8: saved, and also cut after the match
    now.advance(1)
    clipper.tick()
    assert cuts == [] and pressed.exists()
    assert shown == [("Клип сохранён", "по F8: последние 30 с")]
    clipper.disarm()  # the match is over: both are cut, the files deleted
    assert len(cuts) == 2 and not replay.exists() and not pressed.exists()
    assert not left.exists()
    snap = clipper.snapshot()
    assert snap["to_cut"] == 0 and snap["clips"] == 2
    assert not any(s["deferred"] for s in snap["saved"])
    assert shown[-1][0] == "Матч закончился"
