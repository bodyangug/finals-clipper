from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from finals_clipper import builtin_capture
from finals_clipper.builtin_capture import (
    SYNC_FRAMES,
    VK,
    BuiltinRecorder,
    CaptureError,
    Segment,
    capture_args,
    eyes_args,
    last_seconds,
    read_segments,
    small_size,
)
from finals_clipper.config import AppConfig, SessionConfig, load_config
from finals_clipper.game import Window
from finals_clipper.process_audio import GapFiller

ROOT = Path(__file__).resolve().parents[1]


def test_the_segment_list_is_read_and_a_torn_line_skipped() -> None:
    text = "piece0001.ts,0.000000,1.016667\npiece0002.ts,1.016667,2.016667\npiece0003.ts,2.01"
    assert read_segments(text) == [
        Segment("piece0001.ts", 0.0, 1.016667),
        Segment("piece0002.ts", 1.016667, 2.016667),
    ]


def test_the_newest_pieces_cover_the_buffer() -> None:
    pieces = [Segment(f"p{i}.ts", float(i), i + 1.0) for i in range(10)]
    assert [s.name for s in last_seconds(pieces, 3)] == ["p7.ts", "p8.ts", "p9.ts"]
    assert [s.name for s in last_seconds(pieces, 2.5)] == ["p7.ts", "p8.ts", "p9.ts"]
    assert last_seconds(pieces, 100) == pieces  # fewer than asked: all of them


def test_the_detector_frame_keeps_the_window_shape() -> None:
    assert small_size((2560, 1440), 1280) == (1280, 720)
    assert small_size((3440, 1440), 1280) == (1280, 536)  # ultrawide
    assert small_size((1280, 720), 1920) == (1280, 720)  # never larger than the window


def test_capture_args() -> None:
    folder = Path("D:/clips/.buffer")
    args = capture_args(
        "ffmpeg", 4242, folder, codec="hevc_nvenc", cq=23, fps=60, keep=90, audio=True,
    )  # fmt: skip
    line = " ".join(args)
    assert "gfxcapture=hwnd=4242:max_framerate=60:capture_cursor=0[e]" in line
    assert "hwdownload" not in line  # a copy to the CPU here froze the clips
    assert "-f f32le -ar 48000 -ac 2 -i pipe:0" in line and "-map 0:a" in line
    assert "-c:v hevc_nvenc" in line and "-cq 23" in line and "-g 60" in line
    assert "-segment_wrap 110" in line and "-segment_list_size 95" in line
    assert args[-1].endswith("piece%04d.ts") and "-nostdin" not in args
    quiet = capture_args(
        "ffmpeg", 1, folder, codec="h264_nvenc", cq=20, fps=30, keep=90, audio=False,
    )  # fmt: skip
    assert "-nostdin" in quiet and "0:a" not in quiet and "pipe:0" not in quiet
    # The picture's time is put on the sound's clock: time since the launch (the epoch).
    synced = " ".join(
        capture_args(
            "ffmpeg", 7, folder, codec="hevc_nvenc", cq=23, fps=60, keep=90, audio=True,
            epoch_us=1_700_000_000_000_000,
        )
    )  # fmt: skip
    assert "capture_cursor=0,setpts='" in synced and "(ld(0)-1700000000000000)" in synced
    assert f"select='gte(n,{SYNC_FRAMES})'[e]" in synced
    eyes = " ".join(eyes_args("ffmpeg", 4242, (1280, 720)))
    assert "gfxcapture=hwnd=4242:max_framerate=2:" in eyes
    assert "hwdownload,format=bgra,scale=1280:720" in eyes and eyes.endswith("pipe:1")


def test_save_keys_have_key_codes() -> None:
    from finals_clipper.config import SAVE_HOTKEYS

    assert set(VK) == set(SAVE_HOTKEYS)
    assert VK["F8"] == 0x77


def test_silence_is_filled_in_by_the_clock() -> None:
    gaps = GapFiller(0.0, rate=1000, gap_s=0.1)
    gaps.add(50)
    assert gaps.due(0.08) == 0  # a packet late, not a quiet spell
    assert gaps.due(0.5) == 500 - 50 - 20  # quiet: filled in, less a packet's worth
    gaps.add(430)
    assert gaps.due(0.5) == 0


def test_sound_that_comes_after_its_silence_is_dropped() -> None:
    gaps = GapFiller(0.0, rate=1000, gap_s=0.1, ahead_s=0.03)
    gaps.add(gaps.due(1.0))  # a quiet second (as it seemed): filled with silence
    assert gaps.excess(1.0, 10) == 0  # packets in time are kept
    gaps.add(10)
    # Then Windows hands over 300 ms it held back: kept, it would leave the sound 300 ms
    # behind the picture for good. What fits under the clock (and its slack) stays.
    assert gaps.excess(1.0, 300) == 300 - (1000 - 990 + 30)
    assert gaps.excess(5.0, 300) == 0  # long after: nothing is ahead


def test_the_sound_starts_with_the_picture() -> None:
    gaps = GapFiller(10.0, rate=1000)  # the capture's launch: both clocks' time 0
    assert gaps.lead(10.25) == 250  # the first sound came 0.25 s later: silence before it
    gaps.add(250)
    assert gaps.lead(10.25) == 0


# --- the recorder, with a stand-in ffmpeg --------------------------------------------------


class FakeProc:
    def __init__(self, frames: bytes, pid: int = 77) -> None:
        self.stdout = io.BytesIO(frames)
        self.stderr = io.BytesIO(b"")
        self.stdin = None
        self.pid = pid
        self.code: int | None = None
        self.terminated = False

    def poll(self) -> int | None:
        return self.code

    def terminate(self) -> None:
        self.terminated, self.code = True, 0

    def wait(self, timeout: float | None = None) -> int:
        return self.code or 0

    def kill(self) -> None:
        self.code = -9


def window(**kw: Any) -> Window:
    values: dict[str, Any] = {"hwnd": 4242, "pid": 99, "title": "THE FINALS"}
    values.update(client=(0, 0, 2560, 1440), monitor=(0, 0, 2560, 1440), primary=True)
    values.update(monitor_device="DISPLAY1", minimized=False)
    values.update(kw)
    return Window(**values)


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    config = load_config(ROOT / "src" / "finals_clipper" / "default_config.toml")
    builtin = config.builtin.model_copy(update={"audio": False, "detector_width": 64})
    return config.model_copy(update={"builtin": builtin})


def make(
    tmp_path: Path, config: AppConfig, **kw: Any
) -> tuple[BuiltinRecorder, list[list[str]], list[FakeProc]]:
    calls: list[list[str]] = []
    procs: list[FakeProc] = []
    frame = np.full((36, 64, 3), 7, np.uint8).tobytes()

    def popen(args: list[str], **_: Any) -> FakeProc:
        calls.append(args)
        procs.append(FakeProc(frame * 2))
        return procs[-1]

    def remux(src: Path, dest: Path) -> None:  # the bytes as they are
        dest.write_bytes(src.read_bytes())

    kw.setdefault("remux", remux)
    rec = BuiltinRecorder(
        config,
        folder=tmp_path / "buffer",
        find_window=kw.pop("find_window", lambda: window()),
        popen=popen,  # type: ignore[arg-type]
        sleep=kw.pop("sleep", lambda s: None),
        key_down=kw.pop("key_down", lambda vk: False),
        **kw,
    )
    return rec, calls, procs


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(builtin_capture, "capture_ffmpeg", lambda: "ffmpeg")


def test_the_capture_starts_with_the_game_window_and_gives_frames(
    tmp_path: Path, config: AppConfig
) -> None:
    rec, calls, procs = make(tmp_path, config)
    rec.prepare()
    assert len(calls) == 2  # the recording, and the detector's frames
    assert all("gfxcapture=hwnd=4242" in " ".join(c) for c in calls)
    assert rec.alive() and rec.launcher.running() and rec.launcher.owns()
    frame = rec.frame(64)
    assert frame is not None and frame.shape == (36, 64, 3)
    rec.prepare()  # runs already
    assert len(calls) == 2
    rec.start()
    assert rec.recording and rec.is_recording() and rec.started_at is not None
    assert rec.stop() is None and rec.is_recording() is False
    assert rec.launcher.close() and all(p.terminated for p in procs) and not rec.alive()
    with pytest.raises(CaptureError):
        rec.frame(64)  # stopped: the session treats it as OBS gone


def test_no_window_no_capture(tmp_path: Path, config: AppConfig) -> None:
    rec, calls, _ = make(tmp_path, config, find_window=lambda: None)
    with pytest.raises(CaptureError, match="окно игры"):
        rec.prepare()
    rec, calls, _ = make(tmp_path, config, find_window=lambda: window(minimized=True))
    with pytest.raises(CaptureError):
        rec.prepare()
    assert calls == []


def test_a_save_joins_the_newest_pieces_once_the_current_one_is_done(
    tmp_path: Path, config: AppConfig
) -> None:
    buffer_s = config.builtin.buffer_s
    folder = tmp_path / "buffer"
    pieces = int(buffer_s) + 5

    def write(n: int) -> None:
        rows = [f"piece{i:04d}.ts,{i}.0,{i + 1}.0" for i in range(n)]
        (folder / "list.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        for i in range(n):
            (folder / f"piece{i:04d}.ts").write_bytes(bytes([i % 256]) * 3)

    waits: list[float] = []

    def sleep(s: float) -> None:
        waits.append(s)
        if len(waits) == 2:
            write(pieces + 1)  # the piece being written when asked is done

    rec, _, _ = make(tmp_path, config, sleep=sleep)
    rec.prepare()
    write(pieces)
    rec.start()
    saved = rec.save_replay()
    assert saved.parent == tmp_path / "buffer" / "saved" and saved.name.startswith("Replay ")
    assert saved.suffix == ".mp4"
    assert rec.last_replay() is None  # the clipper's own save: it knows it already
    assert not (folder / "saving.ts").exists()
    data = saved.read_bytes()
    assert len(data) == 3 * int(buffer_s)  # the last buffer_s pieces, the new one included
    assert data[-1] == pieces % 256 and data[0] == (pieces + 1 - int(buffer_s)) % 256


def test_a_save_fails_when_the_buffer_does_not_move(tmp_path: Path, config: AppConfig) -> None:
    clock = [0.0]

    def sleep(s: float) -> None:
        clock[0] += s

    rec, _, _ = make(tmp_path, config, sleep=sleep, clock=lambda: clock[0])
    rec.prepare()
    with pytest.raises(CaptureError, match="буфер"):
        rec.save_replay(timeout_s=1.0)


def test_the_save_key_saves_the_buffer_in_a_match(tmp_path: Path, config: AppConfig) -> None:
    pressed = [False]
    rec, _, _ = make(tmp_path, config, key_down=lambda vk: vk == VK["F8"] and pressed[0])
    saves: list[int] = []
    rec._save_by_key = lambda: saves.append(1)  # type: ignore[method-assign]
    rec.prepare()
    import time

    time.sleep(0.15)
    pressed[0] = True
    time.sleep(0.15)
    assert saves == []  # out of a match: nothing
    pressed[0] = False
    rec.start()
    time.sleep(0.15)
    pressed[0] = True
    time.sleep(0.3)  # held: one save
    rec.close()
    assert saves == [1]


def test_builtin_needs_live_mode() -> None:
    with pytest.raises(ValueError, match="builtin"):
        SessionConfig(recorder="builtin", mode="record")
    assert SessionConfig(recorder="builtin", mode="live").recorder == "builtin"


def test_the_capture_follows_the_game_from_its_splash_to_its_window(
    tmp_path: Path, config: AppConfig
) -> None:
    clock = [0.0]
    current = [window(hwnd=1, client=(0, 0, 1200, 675))]  # the splash first
    rec, calls, procs = make(
        tmp_path, config, find_window=lambda: current[0], clock=lambda: clock[0]
    )
    rec.prepare()
    assert "hwnd=1:" in " ".join(calls[-1])
    current[0] = window(hwnd=2)  # the game's own window
    clock[0] += 1
    assert rec.frame(64) is not None and len(calls) == 2  # looked up every few seconds
    clock[0] += 3
    rec.frame(64)
    assert len(calls) == 4 and "hwnd=2:" in " ".join(calls[-1]) and procs[0].terminated
    rec.start()
    clock[0] += 10  # no frame since: a window gone
    assert rec.frame(64) is None or len(calls) == 6
    assert len(calls) == 6 and rec.recording  # started again, still in the match
    rec.close()


def test_a_slow_sound_reader_never_holds_the_capture_up() -> None:
    import threading

    from finals_clipper.process_audio import QueuedSink

    gate = threading.Event()
    got: list[bytes] = []

    def slow(chunk: bytes) -> None:
        gate.wait(5)  # ffmpeg not reading for a while
        got.append(chunk)

    sink = QueuedSink(slow, limit_s=0.001)  # room for 48 frames: 384 bytes
    start = time.perf_counter()
    for n in range(3):
        sink(bytes([n]) * 100)
    assert time.perf_counter() - start < 0.5  # nothing waited
    with pytest.raises(OSError):  # past the room: the reader is taken for gone
        sink(b"\x09" * 100)
    assert sink.failed
    gate.set()
    sink.close()
    sink._thread.join(5)
    assert got == [bytes([n]) * 100 for n in range(3)]  # nothing dropped from the middle


def test_a_stand_in_process_is_left_out_of_the_app_job() -> None:
    from finals_clipper.child_jobs import end_with_app

    assert end_with_app(object()) is False  # no Windows process handle


def pieces_in(folder: Path, n: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    rows = [f"piece{i:04d}.ts,{i}.0,{i + 1}.0" for i in range(n)]
    (folder / "list.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    for i in range(n):
        (folder / f"piece{i:04d}.ts").write_bytes(bytes([i]) * 3)


def test_a_new_capture_clears_the_pieces_but_keeps_the_saves(
    tmp_path: Path, config: AppConfig
) -> None:
    folder = tmp_path / "buffer"
    pieces_in(folder, 5)
    waiting = folder / "saved" / "Replay 2026-12-17 14-00-00.mp4"  # to be cut after the match
    waiting.parent.mkdir()
    waiting.write_bytes(b"x")
    (folder / "mine.txt").write_text("the user's", encoding="utf-8")
    rec, _, _ = make(tmp_path, config)
    rec.prepare()
    assert waiting.exists() and (folder / "mine.txt").exists()
    assert not list(folder.glob("piece*.ts")) and not (folder / "list.csv").exists()
    rec.close()


def test_a_stopped_capture_still_saves_what_it_wrote(tmp_path: Path, config: AppConfig) -> None:
    rec, _, procs = make(tmp_path, config)
    rec.prepare()
    pieces_in(tmp_path / "buffer", 5)
    for p in procs:
        p.code = 1  # the window went: ffmpeg ended
    saved = rec.save_replay()
    assert saved.read_bytes() == b"".join(bytes([i]) * 3 for i in range(5))


def test_only_a_key_save_is_the_last_replay(tmp_path: Path, config: AppConfig) -> None:
    rec, _, _ = make(tmp_path, config)
    rec.prepare()
    pieces_in(tmp_path / "buffer", 5)
    for p in rec.process, rec._eyes:
        p.code = 1  # type: ignore[union-attr]  # saves what is there, at once
    rec._save_by_key()
    key = rec.last_replay()
    assert key is not None
    rec.save_replay()  # the clipper's, right after
    assert rec.last_replay() == key


def test_a_stopped_capture_says_which_ffmpeg_ended_and_why(
    tmp_path: Path, config: AppConfig
) -> None:
    rec, _, procs = make(tmp_path, config)
    rec.prepare()
    rec._errors = [
        "[in#0/gfxcapture] Window closed",
        "[aist#0:0/pcm_f32le @ 0000011deff49440] Guessed Channel Layout: stereo",
        "[fc#0 @ 00000196a1449580] [vo0->#0:0 @ 00000196a1375780] More than 10000 frames "
        "duplicated",
    ]
    procs[0].code = 3
    with pytest.raises(CaptureError) as stopped:
        rec.is_recording()
    # Not the notes on the sound's layout or repeated frames: the line that tells, and the
    # exit code.
    assert str(stopped.value) == (
        "захват остановился: запись ffmpeg, код 3; [in#0/gfxcapture] Window closed"
    )
    assert rec.problem() == "[in#0/gfxcapture] Window closed"


def test_the_pieces_go_when_the_game_exits_and_the_saves_stay(
    tmp_path: Path, config: AppConfig
) -> None:
    rec, _, procs = make(tmp_path, config)
    rec.prepare()
    folder = tmp_path / "buffer"
    pieces_in(folder, 5)
    for p in procs:
        p.code = 1  # the game quit: its window went, ffmpeg ended
    saved = rec.save_replay()  # the clipper saves what waits, then the session closes
    (folder / "mine.txt").write_text("the user's", encoding="utf-8")
    rec.close()
    assert not list(folder.glob("piece*.ts")) and not (folder / "list.csv").exists()
    assert saved.exists() and (folder / "mine.txt").exists()
    rec.close()  # again, or with the folder gone: nothing to do


def test_the_game_closing_its_window_is_no_failure(tmp_path: Path, config: AppConfig) -> None:
    shown: list[Window | None] = [window()]
    rec, _, procs = make(tmp_path, config, find_window=lambda: shown[0])
    rec.prepare()
    rec.start()
    for p in procs:
        p.code = 0  # the window went: ffmpeg ended on its own
    with pytest.raises(CaptureError):
        rec.frame(64)  # the window is still there: the capture failed
    shown[0] = None  # the game closed its window; its process goes a few seconds later
    assert rec.frame(64) is None
    assert rec.is_recording() is True  # the match ends with the game's exit, saves and all
