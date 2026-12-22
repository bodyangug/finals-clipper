"""Session mode: the game and its matches, the capture, and tidying the clips afterwards."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from test_clip_files import write_clip

from finals_clipper import notify
from finals_clipper.config import AppConfig
from finals_clipper.encode import EncodePass
from finals_clipper.recorder import CaptureError, GameRecorder
from finals_clipper.session import (
    HEALTH_S,
    RETRY_S,
    ClipWorker,
    GameWatcher,
    SessionRunner,
)
from finals_clipper.ui.status import Level, check_session

if TYPE_CHECKING:
    from finals_clipper.detectors.match_hud import MatchHud
    from finals_clipper.live_clip import LiveClipper

WHEN = datetime(2026, 12, 12, 20, 0, 0)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def config_with(tmp_path: Path, **sections: Any) -> AppConfig:
    raw: dict[str, Any] = {
        "clip": {"output_dir": str(tmp_path / "clips")},
        "session": {"enabled": True, "match_start_s": 2, "match_end_s": 30},
    }
    for name, values in sections.items():
        raw[name] = {**raw.get(name, {}), **values}
    return AppConfig.model_validate(raw)


# --- the game ------------------------------------------------------------------------------


def test_game_watcher_debounces_start_and_exit() -> None:
    clock = Clock()
    seen = [False]
    watcher = GameWatcher(lambda: seen[0], start_after_s=3, stop_after_s=15, clock=clock)
    assert watcher.poll() is None
    seen[0] = True
    assert watcher.poll() is None  # seen once: not yet
    clock.t += 2
    assert watcher.poll() is None
    clock.t += 1
    assert watcher.poll() == "started" and watcher.running
    seen[0] = False  # the launcher hands over to the game: a gap
    assert watcher.poll() is None
    clock.t += 5
    seen[0] = True
    assert watcher.poll() is None  # back: the gap is forgotten
    seen[0] = False
    assert watcher.poll() is None
    clock.t += 14.9
    assert watcher.poll() is None
    clock.t += 0.1
    assert watcher.poll() == "exited" and not watcher.running


# --- the clips on disk ---------------------------------------------------------------------


def test_clips_are_tidied_only_while_the_game_is_closed(tmp_path: Path) -> None:
    out = tmp_path / "clips"
    old = write_clip(out, "old", 10, WHEN - timedelta(days=30))
    good = write_clip(out, "good", 90, WHEN - timedelta(days=30))
    game = [True]
    passes: list[tuple[Path, str | None]] = []

    def encode(
        folder: Path, enc: Any, *, stop: Any, progress: Any, keys_position: str | None
    ) -> EncodePass:
        passes.append((folder, keys_position))
        progress(0, 2)
        assert worker.snapshot()["encoding"] == 0.0
        return EncodePass(encoded=2, before=500 * 2**20, after=100 * 2**20)

    config = config_with(tmp_path, scoring={"keep_min_score": 20, "keep_low_days": 7})
    worker = ClipWorker(config, game=lambda: game[0], now=lambda: WHEN, encode=encode)
    worker.submit()
    worker.wait()
    assert passes == [] and old.exists()  # in a game: skipped (its exit asks for another)

    game[0] = False
    worker.submit()
    worker.wait()
    assert passes == [(out, config.clip.keys_burn_position())]
    assert not old.exists() and good.exists()
    assert worker.snapshot() == {"encoding": None, "clips": 2, "failed": 0, "freed_gb": 0.4}


def test_a_pass_asked_for_during_a_pass_follows_it(tmp_path: Path) -> None:
    passes: list[int] = []

    def encode(*_: Any, **__: Any) -> EncodePass:
        passes.append(1)
        if len(passes) == 1:
            worker.submit()  # a match ended meanwhile
        raise OSError("the drive is gone")  # and a failure does not end the worker

    worker = ClipWorker(config_with(tmp_path), encode=encode)
    worker.submit()
    worker.wait()
    assert len(passes) == 2 and worker.snapshot()["encoding"] is None


# --- the loop ------------------------------------------------------------------------------


class FakeHud:
    """The match detector: a frame is the string the test put on screen."""

    frame_width = 1280

    def in_match(self, frame: Any) -> bool:
        return bool(frame == "match")


class FakeRecorder:
    """The capture: `broken` is why it cannot run just now."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.saved_dir = folder, folder / "saved"
        self.running = self.recording = False
        self.started_at: float | None = None
        self.broken: str | None = None
        self.screen: str | None = "menu"

    def _check(self) -> None:
        if self.broken:
            self.running = self.recording = False
            raise CaptureError(self.broken)

    def prepare(self) -> None:
        self._check()
        self.running = True

    def frame(self, width: int) -> str | None:
        self._check()
        return self.screen

    def start(self) -> None:
        self._check()
        self.recording, self.started_at = True, 0.0

    def is_recording(self) -> bool:
        self._check()
        return self.recording

    def stop(self) -> None:
        self.recording = False

    def close(self) -> bool:
        ran, self.running = self.running, False
        return ran


class FakeClipper:
    def __init__(self) -> None:
        self.armed = False
        self.calls: list[Any] = []

    def arm(self) -> None:
        self.armed = True
        self.calls.append("arm")

    def disarm(self, *, flush: bool = True) -> None:
        self.armed = False
        self.calls.append(("disarm", flush))

    def after_stop(self, folder: Path | None) -> None:
        self.calls.append(("after_stop", folder))

    def snapshot(self) -> dict[str, Any]:
        return {
            "armed": self.armed, "dry_run": False, "waiting": 0, "saved": [], "clips": 3,
            "to_cut": 0, "quiet_matches": 0,
        }  # fmt: skip


@dataclass
class Rig:
    """A session with a stand-in game, capture and clipper, moved by hand."""

    runner: SessionRunner
    clock: Clock
    recorder: FakeRecorder
    clipper: FakeClipper
    game: list[bool]
    tidied: list[int] = field(default_factory=list)

    def step(self, seconds: float = 0.0) -> dict[str, Any]:
        self.clock.t += seconds
        self.runner.step()
        return self.runner.snapshot()

    def recording(self) -> bool:
        return self.recorder.recording

    def capturing(self) -> bool:
        return self.recorder.running

    def enter_match(self) -> dict[str, Any]:
        self.game[0] = True
        self.step()
        self.recorder.screen = "match"
        self.step()
        return self.step(2)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    clock, game, config = Clock(), [False], config_with(tmp_path)
    recorder, clipper = FakeRecorder(tmp_path / "clips" / ".buffer"), FakeClipper()
    clips = ClipWorker(config)
    runner = SessionRunner(
        config,
        watcher=GameWatcher(lambda: game[0], start_after_s=0, stop_after_s=10, clock=clock),
        recorder=cast("GameRecorder", recorder),
        clipper=cast("LiveClipper", clipper),
        clips=clips,
        hud=cast("MatchHud", FakeHud()),
        dead=lambda frame: frame == "dead",
        clock=clock,
        free_bytes=lambda p: 500 * 10**9,
    )
    made = Rig(runner, clock, recorder, clipper, game)
    clips.submit = lambda: made.tidied.append(1)  # type: ignore[method-assign]
    return made


def test_the_buffer_runs_only_during_matches(rig: Rig) -> None:
    config, saved = rig.runner.config, rig.recorder.saved_dir
    assert rig.step()["phase"] == "idle" and not rig.capturing()
    rig.game[0] = True
    assert rig.step()["phase"] == "waiting"  # the capture is on, no match yet
    assert rig.capturing() and not rig.recording()
    rig.recorder.screen = None
    assert rig.step()["view"] == "захват не видит игру"
    rig.recorder.screen = "menu"
    assert rig.step(5)["view"] == "не в матче" and not rig.recording()

    rig.recorder.screen = "match"
    rig.step()
    assert not rig.recording()  # seen once: not yet
    snap = rig.step(2)
    assert rig.recording() and snap["phase"] == "recording" and rig.clipper.calls == ["arm"]
    assert check_session(config, snap).summary == "матч идёт, буфер включён; клипов: 3"

    rig.recorder.screen = "dead"  # dead or spectating: no HUD, the death bar keeps the match
    assert rig.step()["view"] == "в матче, вы мертвы"
    rig.step(80)
    assert rig.recording()
    rig.recorder.screen = "menu"  # a few seconds without either is not the end of the match
    rig.step()
    rig.step(29)
    assert rig.recording()
    rig.recorder.screen = "match"
    rig.step()
    rig.recorder.screen = "menu"
    rig.step(1)
    snap = rig.step(30)  # the HUD is gone for 30 s: the match is over
    assert not rig.recording() and snap["phase"] == "waiting" and rig.capturing()
    # What waits is saved while the buffer still runs, then the folder is looked through.
    assert rig.clipper.calls == ["arm", ("disarm", True), ("after_stop", saved)]
    assert check_session(config, snap).summary == "ждёт матч"

    rig.recorder.screen = "dead"  # the red bracket can look like the death bar: starts nothing
    assert rig.step(10)["view"] == "не в матче" and not rig.recording()
    assert rig.tidied == []  # the clips wait for the game to close


def test_leaving_the_game_mid_match_ends_it_and_tidies_the_clips(rig: Rig) -> None:
    rig.enter_match()
    assert rig.recording()
    rig.game[0] = False
    rig.step()
    snap = rig.step(10)
    assert snap["phase"] == "idle" and snap["view"] == ""
    assert not rig.capturing() and not rig.recording()  # the capture closes at once
    assert ("disarm", True) in rig.clipper.calls and rig.tidied == [1]
    assert any("захват закрыт" in line for line in snap["log"])


def test_a_capture_that_dies_mid_match_starts_again(rig: Rig) -> None:
    rig.enter_match()
    rig.recorder.broken = "захват остановился"
    snap = rig.step(HEALTH_S)
    assert snap["phase"] == "error" and snap["error"] == "захват остановился"
    # Its buffer is gone: nothing to save from.
    assert rig.clipper.calls[1] == ("disarm", False)
    rig.recorder.broken = None
    assert rig.step()["phase"] == "waiting"  # tried again at the next step
    rig.step()
    assert rig.step(2)["phase"] == "recording" and rig.recording()


def test_a_capture_that_does_not_start_is_retried_while_the_game_runs(rig: Rig) -> None:
    rig.recorder.broken = "окно игры не найдено"
    rig.game[0] = True
    snap = rig.step()
    assert snap["phase"] == "error" and "окно игры не найдено" in snap["error"]
    assert check_session(rig.runner.config, snap).level is Level.WARN
    rig.recorder.broken = None
    assert rig.step(RETRY_S - 1)["phase"] == "error"  # waits for the retry time
    snap = rig.step(1)
    assert snap["phase"] == "waiting" and snap["error"] is None


def test_closing_the_app_mid_match_saves_what_waits(rig: Rig) -> None:
    rig.enter_match()
    rig.runner.stop()
    assert ("disarm", True) in rig.clipper.calls and not rig.capturing()
    rig.runner.stop()  # again: nothing left to end
    assert rig.clipper.calls.count(("disarm", True)) == 1


def test_low_space_is_noted_at_a_match_start(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(notify, "_sink", lambda title, text: shown.append((title, text)))
    rig.runner._free = lambda p: 5 * 10**9  # 5 GB on every drive
    snap = rig.enter_match()
    assert any("мало места" in line for line in snap["log"])
    assert len(shown) == 1 and shown[0][0] == "Мало места на диске"  # one drive, said once


def test_from_config_puts_the_session_together(tmp_path: Path) -> None:
    runner = SessionRunner.from_config(config_with(tmp_path))
    assert isinstance(runner.recorder, GameRecorder)
    assert runner.recorder.folder == tmp_path / "clips" / ".buffer"
    assert runner.clipper._saver is runner.recorder
    runner.watcher.running = True
    assert runner.clips._game()  # no encoding while the game runs

    elsewhere = config_with(tmp_path, recording={"folder": str(tmp_path / "ssd")})
    runner = SessionRunner.from_config(elsewhere, output_dir=tmp_path / "out")
    assert runner.recorder.folder == tmp_path / "ssd"
    assert runner.clips.output_dir == tmp_path / "out"


def test_a_step_failing_the_same_way_logs_its_traceback_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runner = SessionRunner.__new__(SessionRunner)  # only its loop: no game, no recorder
    runner._stop = threading.Event()
    errors = [ValueError("too many values")] * 25 + [None, KeyError("x"), None]

    def step() -> None:
        error = errors.pop(0)
        if not errors:
            runner._stop.set()
        if error is not None:
            raise error

    runner.step = step  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="finals_clipper.session"):
        runner.run(interval_s=0)
    tracebacks = [r for r in caplog.records if r.exc_info]
    assert [r.getMessage() for r in tracebacks] == ["session step failed"] * 2  # one each
    again = [r.getMessage() for r in caplog.records if "failed again" in r.getMessage()]
    assert again == [
        "session step failed again (1): ValueError: too many values",
        "session step failed again (10): ValueError: too many values",
    ]
    assert any("works again (failed 24 times more)" in r.getMessage() for r in caplog.records)


# --- status card ---------------------------------------------------------------------------


def test_session_card(rig: Rig) -> None:
    config = rig.runner.config
    disabled = AppConfig.model_validate(
        {"clip": {"output_dir": "c"}, "session": {"enabled": False}}
    )
    assert check_session(disabled, None).summary.startswith("выключена")
    assert check_session(None, None).level is Level.OFF

    snap = rig.runner.snapshot()
    assert check_session(config, snap).summary == "ждёт игру"
    tidy = {"encoding": 0.4, "clips": 2, "failed": 1, "freed_gb": 0.4}
    card = check_session(config, {**snap, "tidy": tidy})
    assert card.summary == "сжимает клипы, 40%"
    assert ("сжато клипов", "2, освобождено 0.4 ГБ; не вышло: 1 (журнал)") in card.details
    live = {**snap["live"], "quiet_matches": 2}
    card = check_session(config, {**snap, "live": live})
    assert card.level is Level.WARN and card.summary.startswith("2 матча подряд без событий")
