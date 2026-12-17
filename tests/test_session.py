"""Session mode: launching and closing OBS, watching the game, recording, processing."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import psutil
import pytest

from finals_clipper.config import AppConfig, ObsProcessConfig
from finals_clipper.detectors.match_hud import MatchHud
from finals_clipper.encode import EncodePass
from finals_clipper.obs import ObsClient, ObsError, ObsMonitor, ObsRequestError
from finals_clipper.obs_launcher import (
    OBS_SWITCHES,
    ObsLauncher,
    ObsLaunchError,
    crashed_last_time,
    request_close,
    spawn_detached,
)
from finals_clipper.process import ClipResult, ProcessResult
from finals_clipper.session import (
    HEALTH_S,
    HEALTH_TRIES,
    GameWatcher,
    SessionProcessor,
    SessionRecorder,
    SessionRunner,
    newest_recording,
)
from finals_clipper.ui.status import Level, check_session

WHEN = datetime(2026, 12, 12, 20, 0, 0)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


# --- launcher ------------------------------------------------------------------------------


def make_launcher(
    tmp_path: Path, clock: Clock, *, crashed: bool = False, exits_on_close: bool = True
) -> tuple[ObsLauncher, list[int], list[tuple[list[str], Path]], list[int]]:
    exe = tmp_path / "obs" / "bin" / "obs64.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    sentinel = tmp_path / ".sentinel"
    sentinel.mkdir()
    if crashed:
        (sentinel / "run_1234").write_text("")
    running: list[int] = []
    spawned: list[tuple[list[str], Path]] = []
    closed: list[int] = []

    def spawn(args: Any, cwd: Path) -> int:
        spawned.append((list(args), cwd))
        running.append(4242)
        return 4242

    def close(pid: int) -> None:
        closed.append(pid)
        if exits_on_close:
            running.remove(pid)

    def kill(pid: int) -> None:
        closed.append(-pid)  # negative: ended, not asked
        running.remove(pid)

    launcher = ObsLauncher(
        ObsProcessConfig(exe=exe),
        pids=lambda: list(running),
        spawn=spawn,
        close=close,
        kill=kill,
        sentinel=sentinel,
        clock=clock,
        sleep=clock.sleep,
    )
    return launcher, running, spawned, closed


def test_launcher_starts_obs_hidden_with_the_clipper_profile(tmp_path: Path) -> None:
    clock = Clock()
    launcher, _, spawned, _ = make_launcher(tmp_path, clock)
    assert launcher.ensure_running() is True
    [(args, cwd)] = spawned
    assert cwd == launcher.config.exe.parent  # OBS loads its data relative to the exe
    assert args[0] == str(launcher.config.exe) and set(OBS_SWITCHES) <= set(args)
    assert args[-4:] == ["--profile", "FinalsClipper", "--collection", "FinalsClipper"]
    assert launcher.owns()
    assert launcher.ensure_running() is False and len(spawned) == 1  # already running


def test_launcher_leaves_an_obs_it_did_not_start_alone(tmp_path: Path) -> None:
    clock = Clock()
    launcher, running, spawned, closed = make_launcher(tmp_path, clock)
    running.append(777)  # the user opened OBS
    assert launcher.ensure_running() is False and not spawned
    assert not launcher.owns()
    assert launcher.close() is False and not closed


def test_launcher_closes_gently(tmp_path: Path) -> None:
    clock = Clock()
    launcher, _, _, closed = make_launcher(tmp_path, clock)
    launcher.ensure_running()
    assert launcher.close() is True and closed == [4242] and launcher.launched is None


def test_a_refused_close_request_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(args: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args, 1, b"", b"ERROR: can only be terminated forcefully"
        )

    monkeypatch.setattr(subprocess, "run", refuse)
    request_close(4242)
    assert "close request to pid 4242 refused (1): ERROR: can only be terminated" in caplog.text


def test_launcher_never_kills_an_obs_that_has_not_begun_its_shutdown(tmp_path: Path) -> None:
    stubborn, running, _, closed = make_launcher(tmp_path, Clock(), exits_on_close=False)
    stubborn.ensure_running()
    (tmp_path / ".sentinel" / "run_4242").write_text("")  # its "I am running" marker
    assert stubborn.close(timeout_s=5) is False
    assert closed == [4242] and running == [4242]  # asked once, still running, not killed


def test_launcher_ends_an_obs_hung_after_its_shutdown_began(tmp_path: Path) -> None:
    """Marker gone (shutdown under way) but the process stays: a WebSocket client held it."""
    hung, running, _, closed = make_launcher(tmp_path, Clock(), exits_on_close=False)
    hung.ensure_running()
    assert hung.close(timeout_s=5) is True
    assert closed == [4242, -4242] and running == [] and hung.launched is None


def test_launcher_refuses_when_obs_would_ask_about_safe_mode(tmp_path: Path) -> None:
    launcher, _, spawned, _ = make_launcher(tmp_path, Clock(), crashed=True)
    with pytest.raises(ObsLaunchError, match="аварийно"):
        launcher.ensure_running()
    assert not spawned
    assert crashed_last_time(tmp_path / ".sentinel")
    assert not crashed_last_time(tmp_path / "missing")
    assert not crashed_last_time(None)


def test_launcher_needs_obs_installed(tmp_path: Path) -> None:
    launcher = ObsLauncher(
        ObsProcessConfig(exe=tmp_path / "nope.exe"), pids=list, sentinel=tmp_path
    )
    with pytest.raises(ObsLaunchError, match="не найден"):
        launcher.ensure_running()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process flags")
def test_spawn_detached_outlives_its_parent(tmp_path: Path) -> None:
    """A real detached child keeps running after the process that started it exits."""
    marker = tmp_path / "pid.txt"
    starter = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from finals_clipper.obs_launcher import spawn_detached\n"
        "pid = spawn_detached([sys.executable, '-c', 'import time; time.sleep(30)'], Path('.'))\n"
        f"Path({str(marker)!r}).write_text(str(pid))\n"
    )
    subprocess.run([sys.executable, "-c", starter], check=True, timeout=30)
    pid = int(marker.read_text())
    try:
        time.sleep(0.5)
        assert psutil.pid_exists(pid)
    finally:
        psutil.Process(pid).kill()
    assert spawn_detached is not None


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


# --- OBS -----------------------------------------------------------------------------------


class FakeObs:
    """An obs-websocket client that records the session state the way OBS does."""

    def __init__(self, record_dir: Path) -> None:
        self.record_dir = record_dir
        self.active = False
        self.alive = True
        self.calls: list[str] = []
        self.file: Path | None = None
        self.replaying = False
        self.replays: list[Path] = []
        self.saves_files = True  # False: OBS takes the save request and writes nothing

    def request(self, kind: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.alive:
            raise ObsError("не удалось подключиться")
        self.calls.append(kind)
        if kind == "GetVersion":
            return {"obsVersion": "33.0.3"}
        if kind == "GetRecordDirectory":
            return {"recordDirectory": str(self.record_dir)}
        if kind == "GetRecordStatus":
            return {"outputActive": self.active}
        if kind == "StartRecord":
            self.active = True
            self.file = self.record_dir / f"session-{len(self.calls)}.mkv"
            self.file.write_bytes(b"video")
            return {}
        if kind == "StopRecord":
            self.active = False
            return {"outputPath": str(self.file)}
        if kind == "GetReplayBufferStatus":
            return {"outputActive": self.replaying}
        if kind in ("StartReplayBuffer", "StopReplayBuffer"):
            self.replaying = kind == "StartReplayBuffer"
            return {}
        if kind == "SaveReplayBuffer":
            assert self.replaying, "OBS refuses to save a buffer that does not run"
            if not self.saves_files:
                return {}
            replay = self.record_dir / f"Replay {len(self.replays) + 1}.mkv"
            replay.write_bytes(b"replay")
            self.replays.append(replay)
            return {}
        if kind == "GetLastReplayBufferReplay":
            if not self.replays:
                raise ObsRequestError(kind, 604, "no replay saved yet")
            return {"savedReplayPath": str(self.replays[-1])}
        raise AssertionError(kind)

    def close(self) -> None:
        pass

    def on(self) -> bool:
        """Recording right now (a call, so mypy does not narrow it between steps)."""
        return self.active

    def buffering(self) -> bool:
        return self.replaying


def make_recorder(
    tmp_path: Path, clock: Clock, obs: FakeObs, *, replay: bool = False
) -> tuple[SessionRecorder, list[int]]:
    launcher, running, _, _ = make_launcher(tmp_path, clock)
    config = AppConfig.model_validate({"clip": {"output_dir": str(tmp_path / "clips")}}).obs
    config = config.model_copy(update={"process": launcher.config})
    recorder = SessionRecorder(
        config,
        launcher,
        replay=replay,
        client=lambda c: cast("ObsClient", obs),
        clock=clock,
        wall=lambda: time.time(),
        sleep=clock.sleep,
    )
    return recorder, running


def test_recorder_runs_and_saves_the_replay_buffer(tmp_path: Path) -> None:
    clock, obs = Clock(), FakeObs(tmp_path)
    recorder, _ = make_recorder(tmp_path, clock, obs, replay=True)
    recorder.start()
    assert obs.buffering() and recorder.recording and not obs.on()  # no recording
    first = recorder.save_replay()
    second = recorder.save_replay()
    assert (first.name, second.name) == ("Replay 1.mkv", "Replay 2.mkv")
    obs.saves_files = False  # OBS answers, but no new file ever shows up
    with pytest.raises(ObsError, match="did not save"):
        recorder.save_replay(timeout_s=2)
    assert recorder.stop() is None and not obs.buffering()  # the buffer leaves no file


def test_recorder_starts_obs_and_records_then_returns_the_file(tmp_path: Path) -> None:
    clock = Clock()
    rec_dir = tmp_path / "video"
    rec_dir.mkdir()
    obs = FakeObs(rec_dir)
    recorder, running = make_recorder(tmp_path, clock, obs)
    recorder.start()
    assert running == [4242] and obs.on() and recorder.recording
    assert recorder.record_dir == rec_dir
    path = recorder.stop()
    assert path == obs.file and not obs.on() and vars(recorder)["recording"] is False
    assert recorder.stop() is None  # nothing of ours is recording now


def test_recorder_leaves_a_recording_the_user_started(tmp_path: Path) -> None:
    clock = Clock()
    obs = FakeObs(tmp_path)
    obs.active = True
    recorder, _ = make_recorder(tmp_path, clock, obs)
    recorder.start()
    assert recorder.foreign and not recorder.recording and "StartRecord" not in obs.calls
    assert recorder.stop() is None and obs.on() and "StopRecord" not in obs.calls


def test_recorder_finds_the_file_when_obs_dies(tmp_path: Path) -> None:
    clock = Clock()
    rec_dir = tmp_path / "video"
    rec_dir.mkdir()
    old = rec_dir / "old.mkv"
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 3600, time.time() - 3600))
    obs = FakeObs(rec_dir)
    recorder, _ = make_recorder(tmp_path, clock, obs)
    recorder.start()
    obs.alive = False  # OBS crashed: no StopRecord, no outputPath
    assert recorder.stop() == obs.file
    assert newest_recording(rec_dir, time.time() + 60) is None
    assert newest_recording(tmp_path / "missing", 0) is None


# --- processing ----------------------------------------------------------------------------


def config_with(tmp_path: Path, **session: Any) -> AppConfig:
    return AppConfig.model_validate(
        {
            "clip": {"output_dir": str(tmp_path / "clips")},
            "session": {"enabled": True, **session},
            "obs": {"process": {"close_delay_s": 60}},
        }
    )


def fake_process(cut: int) -> Any:
    def process(path: Path, config: AppConfig, **kw: Any) -> ProcessResult:
        kw["progress"]("scan", 1, 2)
        clips = [cast("ClipResult", type("R", (), {"path": path, "skipped": False}))] * cut
        return cast("ProcessResult", type("P", (), {"events": [1] * cut, "clips": clips}))

    return process


def test_processor_cuts_and_keeps_or_deletes_the_recording(tmp_path: Path) -> None:
    video = tmp_path / "session.mkv"
    video.write_bytes(b"video")
    keep = SessionProcessor(
        lambda: config_with(tmp_path),
        process=fake_process(3),
        settle=lambda p: None,
        now=lambda: WHEN,
    )
    done = keep.run(video)
    assert (done.clips, done.events, done.deleted) == (3, 3, False) and video.exists()

    drop = SessionProcessor(
        lambda: config_with(tmp_path, delete_source=True),
        process=fake_process(1),
        settle=lambda p: None,
        now=lambda: WHEN,
    )
    drop.submit(video)
    drop.wait()
    [result] = drop.snapshot()["history"]
    assert result["deleted"] and result["clips"] == 1 and not video.exists()


def test_processor_reports_a_failure_and_goes_on(tmp_path: Path) -> None:
    def broken(path: Path, config: AppConfig, **kw: Any) -> ProcessResult:
        raise ValueError("no frames")

    proc = SessionProcessor(
        lambda: config_with(tmp_path), process=broken, settle=lambda p: None, now=lambda: WHEN
    )
    proc.submit(tmp_path / "a.mkv")
    proc.wait()
    [failed] = proc.snapshot()["history"]
    assert failed["error"] == "no frames" and failed["recording"] == "a.mkv"


def test_clips_are_encoded_only_while_the_game_is_closed(tmp_path: Path) -> None:
    game = [True]
    passes: list[Path] = []

    def encode(out: Path, enc: Any, *, stop: Any, progress: Any, **_: Any) -> EncodePass:
        passes.append(out)
        progress(0, 2)
        return EncodePass(encoded=2, before=500 * 2**20, after=100 * 2**20)

    proc = SessionProcessor(
        lambda: config_with(tmp_path),
        process=fake_process(1),
        settle=lambda p: None,
        now=lambda: WHEN,
        game=lambda: game[0],
        encode=encode,
    )
    proc.submit_encode()
    proc.wait()
    assert passes == []  # in a game: skipped (the game's exit queues one)
    game[0] = False
    proc.submit(tmp_path / "match.mkv")  # cutting a recording queues a pass after it
    proc.wait()
    assert passes == [tmp_path / "clips"]
    snap = proc.snapshot()
    assert snap["encoded"] == {"clips": 2, "failed": 0, "freed_gb": 0.4}
    runner = make_runner(tmp_path)[0]
    card = check_session(config_with(tmp_path), {**runner.snapshot(), "processing": snap})
    assert ("сжато клипов", "2, освобождено 0.4 ГБ") in card.details


def test_processor_saves_the_scan_for_review(tmp_path: Path) -> None:
    video = tmp_path / "match.mkv"
    saved: list[tuple[Any, ...]] = []

    def process(path: Path, config: AppConfig, **kw: Any) -> ProcessResult:
        kw["on_scored"]("info", {"elimination": "track"}, 30.0)
        return cast("ProcessResult", fake_process(2)(path, config, **kw))

    def save(path: Path, info: Any, tracks: Any, config: AppConfig, *, fps: float) -> None:
        saved.append((path, info, tracks, fps))

    proc = SessionProcessor(
        lambda: config_with(tmp_path), process=process, save_scan=save, settle=lambda p: None
    )
    assert proc.run(video).clips == 2
    assert saved == [(video, "info", {"elimination": "track"}, 30.0)]

    def broken(*args: Any, **kw: Any) -> None:
        raise OSError("disk full")

    proc = SessionProcessor(
        lambda: config_with(tmp_path), process=process, save_scan=broken, settle=lambda p: None
    )
    assert proc.run(video).clips == 2  # the clips are cut all the same


def test_processor_waits_for_the_game_to_exit(tmp_path: Path) -> None:
    game = [True]
    cut: list[Path] = []

    def process(path: Path, config: AppConfig, **kw: Any) -> ProcessResult:
        cut.append(path)
        return cast("ProcessResult", fake_process(0)(path, config, **kw))

    proc = SessionProcessor(
        lambda: config_with(tmp_path),
        process=process,
        settle=lambda p: None,
        now=lambda: WHEN,
        hold=lambda: game[0],
        hold_poll_s=0.01,
    )
    proc.submit(tmp_path / "match.mkv")
    deadline = time.monotonic() + 5
    while not proc.snapshot()["waiting_for_game"] and time.monotonic() < deadline:
        time.sleep(0.01)
    snap = proc.snapshot()
    assert snap["waiting_for_game"] and snap["queued"] == ["match.mkv"] and not cut
    runner = make_runner(tmp_path)[0]
    card = check_session(config_with(tmp_path), {**runner.snapshot(), "processing": snap})
    assert ("после выхода из игры", "match.mkv") in card.details

    game[0] = False
    proc.wait()
    assert cut == [tmp_path / "match.mkv"] and not proc.snapshot()["waiting_for_game"]


# --- the loop ------------------------------------------------------------------------------


class FakeHud:
    """The match detector: a frame is the string the test put on screen."""

    frame_width = 1280

    def in_match(self, frame: Any) -> bool:
        return bool(frame == "match")


def make_runner(
    tmp_path: Path, *, hud: bool = False, clipper: Any = None, **session: Any
) -> tuple[SessionRunner, Clock, list[bool], FakeObs, list[int], list[Path]]:
    clock = Clock()
    rec_dir = tmp_path / "video"
    rec_dir.mkdir()
    obs = FakeObs(rec_dir)
    recorder, running = make_recorder(tmp_path, clock, obs, replay=clipper is not None)
    game = [False]
    watcher = GameWatcher(lambda: game[0], start_after_s=0, stop_after_s=10, clock=clock)
    submitted: list[Path] = []
    processor = SessionProcessor(lambda: config_with(tmp_path), settle=lambda p: None)
    processor.submit = submitted.append  # type: ignore[method-assign,assignment]
    runner = SessionRunner(
        config_with(tmp_path, **session),
        watcher=watcher,
        recorder=recorder,
        processor=processor,
        hud=cast("MatchHud", FakeHud()) if hud else None,
        dead=lambda frame: frame == "dead",
        clipper=clipper,
        clock=clock,
        free_bytes=lambda p: 500 * 10**9,
    )
    return runner, clock, game, obs, running, submitted


def test_a_game_session_is_recorded_processed_and_obs_closed(tmp_path: Path) -> None:
    runner, clock, game, obs, running, submitted = make_runner(tmp_path)
    encodes: list[int] = []
    runner.processor.submit_encode = lambda: encodes.append(1)  # type: ignore[method-assign]
    runner.step()
    assert runner.snapshot()["phase"] == "idle" and not running

    game[0] = True
    runner.step()
    snap = runner.snapshot()
    assert snap["phase"] == "recording" and obs.on() and running == [4242]
    assert snap["recording_s"] is not None and snap["obs_ours"]

    game[0] = False
    runner.step()
    clock.t += 10
    runner.step()  # gone for 10 s: the session is over
    assert not obs.on() and submitted == [obs.file]
    assert encodes == [1]  # clips are re-encoded once the game is closed
    assert runner.snapshot()["closing_in_s"] == 60
    clock.t += 59
    runner.step()
    assert running == [4242]  # OBS waits a minute in case the game comes back
    clock.t += 1
    runner.step()
    assert running == [] and runner.snapshot()["closing_in_s"] is None
    assert any("OBS закрыт" in line for line in runner.snapshot()["log"])


def test_only_matches_are_recorded(tmp_path: Path) -> None:
    runner, clock, game, obs, running, submitted = make_runner(
        tmp_path, hud=True, match_start_s=2, match_end_s=30
    )
    screen: list[Any] = [None]
    runner.recorder.frame = lambda width: screen[0]  # type: ignore[method-assign]

    game[0] = True
    runner.step()  # the game is up: OBS starts, but nothing is recorded in the menus
    snap = runner.snapshot()
    assert snap["phase"] == "waiting" and running == [4242] and not obs.on()
    runner.step()
    assert runner.snapshot()["view"] == "OBS не видит игру"
    screen[0] = "menu"
    clock.t += 5
    runner.step()
    assert runner.snapshot()["view"] == "не в матче" and not obs.on()

    screen[0] = "match"
    runner.step()
    assert not obs.on()  # seen once: not yet
    clock.t += 2
    runner.step()
    first = obs.file
    assert obs.on() and runner.snapshot()["phase"] == "recording"
    assert check_session(runner.config, runner.snapshot()).summary.startswith("пишет матч")

    screen[0] = "dead"  # dead or spectating: the HUD is gone, the death bar keeps the match
    runner.step()
    assert runner.snapshot()["view"] == "в матче, вы мертвы"
    clock.t += 80
    runner.step()
    assert obs.on()
    screen[0] = "menu"  # a few seconds without either is not the end of the match
    runner.step()
    clock.t += 29
    runner.step()
    assert obs.on()
    screen[0] = "match"
    runner.step()
    screen[0] = "menu"
    clock.t += 1
    runner.step()
    clock.t += 30
    runner.step()  # the HUD is gone for 30 s: the match is over
    assert not obs.on() and submitted == [first] and runner.snapshot()["phase"] == "waiting"
    assert check_session(runner.config, runner.snapshot()).summary == "ждёт матч"

    screen[0] = "dead"  # the red bracket can look like the death bar: it starts nothing
    clock.t += 10
    runner.step()
    assert not obs.on() and runner.snapshot()["view"] == "не в матче"

    screen[0] = "match"  # the next match is a new recording
    runner.step()
    clock.t += 2
    runner.step()
    assert obs.on() and obs.file != first
    game[0] = False  # leaving the game mid-match ends its recording too
    runner.step()
    clock.t += 10
    runner.step()
    assert not obs.on() and submitted == [first, obs.file]
    assert runner.snapshot()["phase"] == "idle"


class StubClipper:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def arm(self) -> None:
        self.calls.append("arm")

    def disarm(self, *, flush: bool = True) -> None:
        self.calls.append(("disarm", flush))

    def after_stop(self, folder: Path | None) -> None:
        self.calls.append("after_stop")

    def snapshot(self) -> dict[str, Any]:
        return {"armed": True, "dry_run": False, "waiting": 0, "saved": [], "clips": 3}


def test_live_mode_keeps_the_replay_buffer_during_a_match(tmp_path: Path) -> None:
    clipper = StubClipper()
    runner, clock, game, obs, _, submitted = make_runner(
        tmp_path, hud=True, clipper=clipper, mode="live", match_start_s=2, match_end_s=30
    )
    screen: list[Any] = ["menu"]
    runner.recorder.frame = lambda width: screen[0]  # type: ignore[method-assign]
    game[0] = True
    runner.step()
    assert not obs.buffering() and clipper.calls == []  # menus: no buffer

    screen[0] = "match"
    runner.step()
    clock.t += 2
    runner.step()
    assert obs.buffering() and not obs.on() and clipper.calls == ["arm"]
    card = check_session(runner.config, runner.snapshot())
    assert card.summary == "матч идёт, буфер включён; клипов: 3"

    screen[0] = "menu"
    runner.step()
    clock.t += 30
    runner.step()  # the match is over: what waits is saved, then the buffer stops
    assert clipper.calls == ["arm", ("disarm", True), "after_stop"] and not obs.buffering()
    assert submitted == []  # nothing recorded, nothing to process
    assert obs.calls.index("StopReplayBuffer") > 0


def test_obs_dying_while_waiting_for_a_match_is_retried(tmp_path: Path) -> None:
    runner, clock, game, obs, _, _ = make_runner(tmp_path, hud=True, match_start_s=0)

    def frame(width: int) -> Any:
        obs.request("GetVersion")  # fails while OBS is gone
        return "match"

    runner.recorder.frame = frame  # type: ignore[method-assign]
    game[0] = True
    runner.step()
    obs.alive = False
    runner.step()
    assert runner.snapshot()["phase"] == "error" and "OBS" in (runner.snapshot()["error"] or "")
    obs.alive = True
    clock.t += 30
    runner.step()  # retry: OBS is back, waiting again
    assert runner.snapshot()["phase"] == "waiting"
    runner.step()
    runner.step()
    assert obs.on()


def test_a_game_started_again_keeps_obs(tmp_path: Path) -> None:
    runner, clock, game, obs, running, submitted = make_runner(tmp_path)
    game[0] = True
    runner.step()
    game[0] = False
    runner.step()
    clock.t += 10
    runner.step()
    first = obs.file
    clock.t += 30
    game[0] = True
    runner.step()  # back before OBS was closed
    assert obs.on() and obs.file != first and runner.snapshot()["closing_in_s"] is None
    clock.t += 120
    runner.step()
    assert running == [4242] and submitted == [first]


def test_obs_dying_mid_game_saves_what_was_recorded_and_starts_again(tmp_path: Path) -> None:
    runner, clock, game, obs, _, submitted = make_runner(tmp_path)
    game[0] = True
    runner.step()
    first = obs.file
    obs.active = False  # OBS stopped writing on its own
    clock.t += 10
    runner.step()
    assert submitted == [first] and runner.snapshot()["phase"] == "error"
    clock.t += 2
    runner.step()  # tries again right away
    assert obs.on() and obs.file != first and runner.snapshot()["phase"] == "recording"


def test_other_obs_connections_let_go_before_obs_is_closed(tmp_path: Path) -> None:
    runner, clock, game, _, running, _ = make_runner(tmp_path)
    order: list[str] = []
    runner.before_obs_close = lambda: order.append(f"hook, OBS running: {bool(running)}")
    game[0] = True
    runner.step()
    game[0] = False
    runner.step()
    clock.t += 10
    runner.step()
    clock.t += 60
    runner.step()
    assert order == ["hook, OBS running: True"] and running == []


def test_monitor_holds_off_while_obs_closes() -> None:
    clock = Clock()
    monitor = ObsMonitor(clock=clock)
    monitor.hold(30)
    config = AppConfig.model_validate({"clip": {"output_dir": "c"}, "obs": {"port": 1}}).obs
    with pytest.raises(ObsError, match="закрывается"):
        monitor.read(config)
    clock.t += 31
    with pytest.raises(ObsError, match="подключиться"):  # tries again: nothing on port 1
        monitor.read(config)


def test_failed_start_is_retried_while_the_game_runs(tmp_path: Path) -> None:
    runner, clock, game, obs, _, _ = make_runner(tmp_path)
    obs.alive = False
    game[0] = True
    runner.step()
    snap = runner.snapshot()
    assert snap["phase"] == "error" and "подключиться" in snap["error"]
    obs.alive = True
    clock.t += 10
    runner.step()
    assert not obs.on()  # waits for the retry time
    clock.t += 30
    runner.step()
    assert obs.on() and runner.snapshot()["phase"] == "recording"


# --- status card ---------------------------------------------------------------------------


def test_session_card(tmp_path: Path) -> None:
    disabled = AppConfig.model_validate({"clip": {"output_dir": "c"}})
    assert check_session(disabled, None).summary.startswith("выключена")
    assert check_session(None, None).level is Level.OFF

    runner, _, game, _, _, _ = make_runner(tmp_path)
    config = config_with(tmp_path)
    assert check_session(config, runner.snapshot()).summary == "ждёт игру"
    game[0] = True
    runner.step()
    card = check_session(config, runner.snapshot())
    assert card.level is Level.OK and card.summary.startswith("пишет сессию")
    error = {**runner.snapshot(), "phase": "error", "error": "OBS не отвечает"}
    assert check_session(config, error).level is Level.WARN
    busy = runner.snapshot()
    busy["phase"] = "idle"
    busy["processing"] = {
        "busy": {"recording": "s.mkv", "stage": "scan", "share": 0.4},
        "queued": [],
        "history": [
            {"recording": "a.mkv", "finished_at": "2026-12-12T20:01:00", "clips": 4, "kept": 0,
             "events": 5, "pruned": 0, "deleted": False, "error": None},
        ],
    }  # fmt: skip
    card = check_session(config, busy)
    assert card.summary == "режет клипы из s.mkv"
    assert ("нарезка", "s.mkv: scan 40%") in card.details
    assert ("20:01 a.mkv", "клипов 4") in card.details


def test_low_space_on_the_clips_drive_is_noted_at_a_match_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from finals_clipper import notify

    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(notify, "_sink", lambda title, text: shown.append((title, text)))
    runner, _clock, game, _obs, _running, _ = make_runner(tmp_path)
    runner._free = lambda p: 5 * 10**9  # 5 GB on every drive
    game[0] = True
    runner.step()
    assert any("мало места" in line for line in runner.snapshot()["log"])
    assert len(shown) == 1 and shown[0][0] == "Мало места на диске"  # one drive, said once


def test_obs_not_answering_once_does_not_lose_the_recording(tmp_path: Path) -> None:
    runner, clock, game, obs, _running, submitted = make_runner(tmp_path)
    runner.processor.submit_encode = lambda: None  # type: ignore[method-assign]
    game[0] = True
    runner.step()
    assert runner.recorder.recording and obs.on()
    answer = obs.request
    misses = {"left": HEALTH_TRIES - 1}

    def busy(kind: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        if kind == "GetVersion" and misses["left"]:
            misses["left"] -= 1
            raise ObsError("timed out")
        return answer(kind, data)

    obs.request = busy  # type: ignore[method-assign]
    for _ in range(HEALTH_TRIES):
        clock.t += HEALTH_S + 1
        runner.step()
    # Busy, not gone: still our recording, nothing cut from a file OBS still writes.
    assert runner.recorder.recording and not runner.recorder.foreign and submitted == []
    game[0] = False
    for _ in range(3):
        clock.t += 11
        runner.step()
    assert obs.calls.count("StopRecord") == 1 and not obs.on()


def test_clips_are_encoded_between_matches(tmp_path: Path) -> None:
    clipper = StubClipper()
    runner, clock, game, _, _, _ = make_runner(
        tmp_path, hud=True, clipper=clipper, mode="live", match_start_s=2, match_end_s=30
    )
    encodes: list[bool] = []  # in a match when the pass was queued
    runner.processor.submit_encode = lambda: encodes.append(runner.in_match())  # type: ignore[method-assign]
    screen: list[Any] = ["menu"]
    runner.recorder.frame = lambda width: screen[0]  # type: ignore[method-assign]
    game[0] = True
    runner.step()
    screen[0] = "match"
    runner.step()
    clock.t += 2
    runner.step()
    assert runner.in_match() and encodes == []
    screen[0] = "menu"
    runner.step()
    clock.t += 30
    runner.step()  # the match is over: its clips are cut, then encoded in the menus
    assert encodes == [False] and not runner.in_match()
    screen[0] = "match"
    runner.step()
    clock.t += 2
    runner.step()
    assert runner.in_match()  # a pass running now stops after the clip at hand


def test_between_matches_off_waits_for_the_game_to_close(tmp_path: Path) -> None:
    clipper = StubClipper()
    runner, clock, game, _, _, _ = make_runner(
        tmp_path, hud=True, clipper=clipper, mode="live", match_start_s=2, match_end_s=30
    )
    clip = runner.config.clip
    encode = clip.encode.model_copy(update={"between_matches": False})
    runner.config = runner.config.model_copy(
        update={"clip": clip.model_copy(update={"encode": encode})}
    )
    encodes: list[int] = []
    runner.processor.submit_encode = lambda: encodes.append(1)  # type: ignore[method-assign]
    screen: list[Any] = ["match"]
    runner.recorder.frame = lambda width: screen[0]  # type: ignore[method-assign]
    game[0] = True
    runner.step()
    clock.t += 2
    runner.step()
    screen[0] = "menu"
    runner.step()
    clock.t += 30
    runner.step()
    assert encodes == []
    game[0] = False
    runner.step()
    clock.t += 10
    runner.step()
    assert encodes == [1]


def test_from_config_encodes_only_out_of_matches(tmp_path: Path) -> None:
    runner = SessionRunner.from_config(config_with(tmp_path, mode="live"))
    proc = runner.processor
    runner.watcher.running = True
    runner._state.phase = "waiting"
    assert not proc._game()  # the menus
    runner._state.phase = "recording"
    assert proc._game()


def test_from_config_uses_the_builtin_recorder_when_asked(tmp_path: Path) -> None:
    from finals_clipper.builtin_capture import BuiltinRecorder

    runner = SessionRunner.from_config(config_with(tmp_path, mode="live", recorder="builtin"))
    assert isinstance(runner.recorder, BuiltinRecorder)
    assert runner.recorder.folder == tmp_path / "clips" / ".buffer"
    assert runner.clipper is not None and runner.clipper._saver is runner.recorder
    assert runner._who == "Захват"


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


def test_the_built_in_recording_waits_for_the_game_exit_to_encode(tmp_path: Path) -> None:
    from finals_clipper.session import encode_between_matches

    obs = config_with(tmp_path, recorder="obs")
    assert encode_between_matches(obs) is obs.clip.encode.between_matches
    assert encode_between_matches(config_with(tmp_path, recorder="builtin", mode="live")) is False
