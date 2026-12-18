"""The built-in recorder: the game captured by ffmpeg itself, no OBS ([session] recorder).

ffmpeg takes the game's window through Windows' own capture (Windows.Graphics.Capture, as
the yellow-border screenshot tools do: nothing is put into the game), encodes it on the GPU
and writes a rolling buffer of one-second MPEG-TS pieces. Saving the buffer joins the last
`buffer_s` of pieces into one file, the way OBS's replay buffer saves: the live clipper cuts
its clips out of that file exactly as it does out of OBS's.

Unlike OBS's buffer, which sits in memory and is written out at once (1.5 GB in a second,
mid-fight), this one goes to the disk a little at a time, and a save copies a few hundred
MB at low priority.

The game's sound comes from Windows' process loopback (`process_audio`): only the game,
like OBS's game capture. The same ffmpeg also hands out a small frame twice a second for
the match HUD detector, so the game is captured once.

Works with the `SessionRunner` in place of `SessionRecorder`: its errors are `ObsError`s,
so the session handles a capture that stops the way it handles OBS stopping.
"""

from __future__ import annotations

import contextlib
import csv
import io
import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import IO, TYPE_CHECKING

import numpy as np

from finals_clipper.child_jobs import end_with_app
from finals_clipper.media import MediaError, find_tool, run_tool
from finals_clipper.obs import ObsError
from finals_clipper.process_audio import (
    FFMPEG_FORMAT,
    RATE,
    AudioError,
    ProcessAudio,
    QueuedSink,
    silence,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from finals_clipper.config import AppConfig
    from finals_clipper.game import Window

log = logging.getLogger(__name__)

SEGMENT_S = 1  # one keyframe a second, one piece a second: a save is precise to it
SMALL_FPS = 2  # frames a second for the match HUD detector
# The game opens a small splash window first and its own window later: the window followed
# is looked up this often, and a capture without a frame for STALE_S starts again.
WINDOW_CHECK_S = 3.0
STALE_S = 6.0
# ffmpeg's notes that are no reason for anything: the raw sound's layout, a repeat count,
# and frames repeated while the window showed nothing new (a menu, a loading screen).
NOTE = re.compile(r"Guessed Channel Layout|Last message repeated|frames duplicated")
REPLAY_PREFIX = "Replay"  # the name the live clipper looks for, as OBS's saves
NO_WINDOW = 0x08000000
BELOW_NORMAL = subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0
# Virtual-key codes of the save keys ([obs] save_hotkey names them).
VK = {
    **{f"F{n}": 0x6F + n for n in range(5, 13)},
    "Insert": 0x2D,
    "Home": 0x24,
    "PageUp": 0x21,
    "Pause": 0x13,
    "Num*": 0x6A,
    "Num+": 0x6B,
}


class CaptureError(ObsError):
    """The built-in capture cannot run or stopped; the message is safe to show."""


_capture_ffmpeg: str | None = None


def capture_ffmpeg() -> str:
    """An ffmpeg with Windows' window capture (gfxcapture, ffmpeg 8 and later): the app's
    own copy, or from source the one the exe is built with, else PATH's if it has it."""
    global _capture_ffmpeg
    if _capture_ffmpeg is not None:
        return _capture_ffmpeg
    from finals_clipper.paths import bundled_root

    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    candidates = [str(bundled_root() / "packaging" / "ffmpeg" / exe)]
    with contextlib.suppress(MediaError):
        candidates.insert(0, find_tool("ffmpeg"))
    for path in candidates:
        try:
            out = subprocess.run(
                [path, "-hide_banner", "-filters"],
                capture_output=True, timeout=10, creationflags=NO_WINDOW,
            ).stdout  # fmt: skip
        except (OSError, subprocess.TimeoutExpired):
            continue
        if b"gfxcapture" in out:
            _capture_ffmpeg = path
            return path
    raise CaptureError("нужен ffmpeg 8+ (захват окна, gfxcapture)")


@dataclass(frozen=True, slots=True)
class Segment:
    name: str
    start: float  # seconds into the stream
    end: float

    @property
    def length(self) -> float:
        return self.end - self.start


def read_segments(text: str) -> list[Segment]:
    """ffmpeg's segment list (csv: name,start,end), oldest first; a torn last line skipped."""
    found = []
    for row in csv.reader(io.StringIO(text)):
        try:
            found.append(Segment(row[0], float(row[1]), float(row[2])))
        except (IndexError, ValueError):
            continue
    return found


def last_seconds(segments: Sequence[Segment], seconds: float) -> list[Segment]:
    """The newest pieces covering at least `seconds` (all of them if they are fewer)."""
    picked: list[Segment] = []
    total = 0.0
    for seg in reversed(segments):
        if total >= seconds:
            break
        picked.append(seg)
        total += seg.length
    return picked[::-1]


def small_size(window: tuple[int, int], width: int) -> tuple[int, int]:
    """The detector frame's size: `width` wide (even), the window's shape."""
    w, h = window
    width = min(width, w) // 2 * 2
    return width, max(2, round(width * h / w / 2) * 2)


# The picture's time is the capture's own (QPC) counted from its first frame, the sound's is
# its length counted from its first sample: two different starts, ~0.2 s apart and more
# under load, the sound that much behind the picture. Both are put on one clock instead:
# time since `epoch` (the capture's launch). The picture gets there through the wall clock
# when its frames reach the filter; the earliest of the first SYNC_FRAMES frames (the one
# least held up) sets that, and those frames are left out.
SYNC_FRAMES = 30
# A frame reaches the filter about this long after the window showed it (measured: a window
# flashing and beeping at once, its sound ~40 ms ahead of its picture without this).
FRAME_DELAY_US = 35_000


def video_clock(epoch_us: int) -> str:
    """ffmpeg filters: the picture's time on the clock since `epoch_us` (wall, µs)."""
    # When the capture's time 0 was, on the wall clock.
    lag = f"RTCTIME-{FRAME_DELAY_US}-PTS*TB*1000000"
    return (
        f"setpts='if(lt(N,{SYNC_FRAMES}),"
        f"st(0,if(eq(N,0),{lag},min(ld(0),{lag})))*0+PTS,"
        f"PTS+(ld(0)-{epoch_us})/1000000/TB)',"
        f"select='gte(n,{SYNC_FRAMES})'"
    )


def capture_args(
    ffmpeg: str,
    hwnd: int,
    folder: Path,
    *,
    codec: str,
    cq: int,
    fps: int,
    keep: int,
    audio: bool,
    epoch_us: int | None = None,
) -> list[str]:
    """ffmpeg: the window's picture (and the sound from stdin) to a rolling set of pieces.

    The picture stays on the GPU from the capture to the encoder: a copy to the CPU in the
    same ffmpeg (for the detector's frames) held the whole graph up twice a second, and the
    clips froze for 0.1-0.2 s every half second. The detector has its own ffmpeg (`eyes_args`).
    """
    clock = f",{video_clock(epoch_us)}" if epoch_us is not None else ""
    graph = f"gfxcapture=hwnd={hwnd}:max_framerate={fps}:capture_cursor=0{clock}[e]"
    sound = [*FFMPEG_FORMAT, "-i", "pipe:0"] if audio else []
    return [
        ffmpeg, "-hide_banner", "-v", "warning", *([] if audio else ["-nostdin"]),
        *sound, "-filter_complex", graph,
        "-map", "[e]", *(["-map", "0:a"] if audio else []),
        "-c:v", codec, "-preset", "p4", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
        "-bf", "0", "-g", str(fps * SEGMENT_S),
        *(["-c:a", "aac", "-b:a", "160k"] if audio else []),
        "-f", "segment", "-segment_time", str(SEGMENT_S), "-segment_format", "mpegts",
        "-segment_wrap", str(keep + 20), "-segment_list", str(folder / "list.csv"),
        "-segment_list_type", "csv", "-segment_list_size", str(keep + 5),
        str(folder / "piece%04d.ts"),
    ]  # fmt: skip


def eyes_args(ffmpeg: str, hwnd: int, small: tuple[int, int]) -> list[str]:
    """ffmpeg: the window's picture, SMALL_FPS frames a second, `small` px BGR24 to stdout:
    the match HUD detector's frames, in a capture of their own (see `capture_args`)."""
    graph = (
        f"gfxcapture=hwnd={hwnd}:max_framerate={SMALL_FPS}:capture_cursor=0,"
        f"hwdownload,format=bgra,scale={small[0]}:{small[1]}"
    )
    return [
        ffmpeg, "-hide_banner", "-v", "warning", "-nostdin", "-filter_complex", graph,
        "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
    ]  # fmt: skip


def remux_to_mp4(src: Path, dest: Path) -> None:
    """The joined pieces as MP4, as they are (MediaError if ffmpeg cannot)."""
    result = run_tool(
        [
            capture_ffmpeg(), "-v", "error", "-nostdin", "-y", "-i", str(src),
            "-map", "0", "-c", "copy", "-f", "mp4", str(dest),
        ],
        capture_output=True,
        check=False,
    )  # fmt: skip
    if result.returncode != 0:
        dest.unlink(missing_ok=True)
        error = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise MediaError("remux: " + (error[-1] if error else f"exit {result.returncode}"))


class _Launcher:
    """What the session asks of OBS's launcher, for the built-in capture."""

    def __init__(self, recorder: BuiltinRecorder) -> None:
        self._rec = recorder

    @property
    def launched(self) -> object | None:
        return self._rec.process

    def running(self) -> bool:
        return self._rec.alive()

    def owns(self) -> bool:
        return self._rec.process is not None

    def ensure_running(self) -> bool:
        self._rec.prepare()
        return True

    def close(self, timeout_s: float = 5.0) -> bool:
        return self._rec.close()


class BuiltinRecorder:
    """The game's window to a rolling buffer on disk; `save_replay` writes it out.

    The capture runs from `prepare` (the game started: the HUD detector needs frames)
    to `close`; `start`/`stop` only mark a match (live mode keeps the buffer meanwhile).
    """

    replay = True  # a replay buffer, no recording of its own
    foreign = False

    def __init__(
        self,
        config: AppConfig,
        *,
        folder: Path,
        find_window: Callable[[], Window | None] | None = None,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = datetime.now,
        key_down: Callable[[int], bool] | None = None,
        in_front: Callable[[], bool] | None = None,
        remux: Callable[[Path, Path], None] | None = None,
    ) -> None:
        self.config = config
        self._remux = remux or remux_to_mp4
        self.folder = folder  # the rolling pieces
        self.record_dir: Path | None = folder / "saved"  # saves, as OBS's folder
        self._find_window = find_window or self._game_window
        self._popen, self._clock, self._wall, self._sleep, self._now = (
            popen, clock, wall, sleep, now
        )  # fmt: skip
        self._key_down = key_down or _key_down
        self._in_front = in_front
        self.launcher = _Launcher(self)
        self.process: subprocess.Popen[bytes] | None = None
        self.recording = False
        self.started_at: float | None = None
        self._audio: ProcessAudio | _Silence | None = None
        self._sink: QueuedSink | None = None
        self._small = (0, 0)
        self._frame: np.ndarray | None = None
        self._frame_at = 0.0  # when the last frame came (clock)
        self._hwnd = 0  # the window captured
        self._window_checked = 0.0
        self._eyes: subprocess.Popen[bytes] | None = None  # the detector's frames
        self._errors: list[str] = []
        self._failure: str | None = None  # why the capture did not start, for the page
        self._last: Path | None = None
        self._lock = threading.RLock()
        self._saving = threading.Lock()
        self._stop_keys = threading.Event()

    # --- the capture --------------------------------------------------------------------

    def alive(self) -> bool:
        return all(p is not None and p.poll() is None for p in (self.process, self._eyes))

    def problem(self) -> str | None:
        """What ffmpeg said last, when it stopped or did not start."""
        return self._said(2) or self._failure

    def _said(self, last: int) -> str:
        """ffmpeg's last lines that say something: not its notes on a stream's layout."""
        lines = [line for line in self._errors if not NOTE.search(line)]
        return "; ".join(lines[-last:])

    def _window_gone(self) -> bool:
        """The capture ended because the game closed its window: the game is on its way out
        (its process outlives the window by a few seconds), which is no failure."""
        return not self.alive() and self._find_window() is None

    def _stopped(self) -> CaptureError:
        """Which ffmpeg ended, with its exit code and what it said."""
        parts = [
            f"{name} ffmpeg, код {code}"
            for name, p in (("запись", self.process), ("кадры", self._eyes))
            if p is not None and (code := p.poll()) is not None
        ]
        if said := self._said(2):
            parts.append(said)
        return CaptureError("захват остановился: " + ("; ".join(parts) or "—"))

    def prepare(self) -> None:
        """Make sure the capture runs; CaptureError if it cannot (no window yet, no GPU)."""
        with self._lock:
            if self.alive():
                return
            self._close_locked()
            try:
                self._launch()
            except CaptureError as exc:
                self._failure = str(exc)
                raise
            self._failure = None

    def _launch(self) -> None:
        cfg = self.config.builtin
        window = self._find_window()
        if window is None or window.minimized or min(window.size) <= 0:
            raise CaptureError("окно игры не найдено (или свёрнуто)")
        with self._saving:  # a save copying the old pieces finishes first
            self._clear_pieces()  # an old list would pass for this one
        assert self.record_dir is not None
        self.record_dir.mkdir(parents=True, exist_ok=True)
        keep = int(cfg.buffer_s / SEGMENT_S)
        self._small = small_size(window.size, cfg.detector_width)
        self._hwnd = window.hwnd
        self._frame_at = self._window_checked = self._clock()
        ffmpeg = capture_ffmpeg()
        # The sound's first sample and the picture's time 0 are both this moment.
        epoch, epoch_us = time.perf_counter(), time.time_ns() // 1000
        args = capture_args(
            ffmpeg, window.hwnd, self.folder, codec=cfg.codec, cq=cfg.cq, fps=cfg.fps,
            keep=keep, audio=cfg.audio, epoch_us=epoch_us,
        )  # fmt: skip
        self._errors = []
        self._frame = None
        try:
            proc = self._popen(
                args,
                stdin=subprocess.PIPE if cfg.audio else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
                # Normal priority: below the normal one, a heavy fight (the game at full
                # tilt) left the capture without time and the clip stuttered for seconds.
                creationflags=NO_WINDOW,
            )
            self.process = proc
            end_with_app(proc)  # never left capturing after the app is gone
            threading.Thread(target=self._read_errors, args=(proc,), daemon=True).start()
            eyes = self._popen(
                eyes_args(ffmpeg, window.hwnd, self._small),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=NO_WINDOW | BELOW_NORMAL,
            )
        except OSError as exc:
            self._close_locked()
            raise CaptureError(f"ffmpeg не запускается: {exc}") from exc
        self._eyes = eyes
        end_with_app(eyes)
        threading.Thread(target=self._read_frames, args=(eyes,), daemon=True).start()
        threading.Thread(target=self._read_errors, args=(eyes,), daemon=True).start()
        if cfg.audio:
            self._audio = self._start_audio(proc, window.pid, epoch)
        if not self._wait_for_frame(proc, 8.0):
            problem = self._said(3) or "нет кадров"
            self._close_locked()
            raise CaptureError(f"захват окна не начался: {problem}")
        self._stop_keys = threading.Event()  # its own: an old watcher never wakes up again
        threading.Thread(target=self._watch_key, args=(self._stop_keys,), daemon=True).start()
        log.info(
            "built-in capture started: window %dx%d, %s cq %d, buffer %.0f s in %s",
            *window.size, cfg.codec, cfg.cq, cfg.buffer_s, self.folder,
        )  # fmt: skip

    def _clear_pieces(self) -> None:
        """The last capture's pieces and list go; saves waiting to be cut stay (in `saved`),
        and so does anything else in the folder (it may be one the user picked)."""
        self.folder.mkdir(parents=True, exist_ok=True)
        for path in [
            *self.folder.glob("piece*.ts"),
            self.folder / "list.csv",
            self.folder / "saving.ts",
        ]:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    def _start_audio(
        self, proc: subprocess.Popen[bytes], pid: int, epoch: float
    ) -> ProcessAudio | _Silence:
        assert proc.stdin is not None
        sink = QueuedSink(proc.stdin.write)  # ffmpeg reads it in bursts: never wait on it
        self._sink = sink
        audio = ProcessAudio(pid, sink, start=epoch)
        try:
            audio.start()
            return audio
        except AudioError as exc:  # the clips are made all the same, without the sound
            log.warning("no game sound (%s): silence instead", exc)
            quiet = _Silence(sink, epoch)
            quiet.start()
            return quiet

    def _wait_for_frame(self, proc: subprocess.Popen[bytes], timeout_s: float) -> bool:
        deadline = self._clock() + timeout_s
        while self._frame is None:
            if not self.alive() or proc.poll() is not None or self._clock() >= deadline:
                return False
            self._sleep(0.05)
        return True

    def _read_frames(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        w, h = self._small
        size = w * h * 3
        while True:
            data = _read_exact(proc.stdout, size)
            if data is None or proc is not self._eyes:  # ended, or a capture before this one
                return
            self._frame = np.frombuffer(data, np.uint8).reshape(h, w, 3)
            self._frame_at = self._clock()

    def _read_errors(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if proc is not self.process and proc is not self._eyes:
                return  # a capture before this one
            if line:
                self._errors = [*self._errors[-19:], line]
                log.debug("ffmpeg: %s", line)

    def close(self) -> bool:
        """Stop the capture (the game is gone); True if it ran. Its pieces go too, ~2 MB a
        second of buffer: what the match needed is saved by now (the clipper saves what
        waits when the game exits, before the session closes the capture)."""
        with self._lock:
            ran = self._close_locked()
            if self.folder.is_dir():
                with self._saving:  # a save still joining pieces finishes first
                    self._clear_pieces()
            return ran

    def _close_locked(self) -> bool:
        self._stop_keys.set()
        if self._audio is not None:
            self._audio.stop()
            self._audio = None
        if self._sink is not None:
            self._sink.close()
            self._sink = None
        proc, self.process = self.process, None
        eyes, self._eyes = self._eyes, None
        self.recording = False
        ran = False
        for p in (proc, eyes):
            if p is None or p.poll() is not None:
                continue
            ran = ran or p is proc
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        if ran:
            log.info("built-in capture stopped")
        return ran

    # --- what the session asks ----------------------------------------------------------

    def frame(self, width: int) -> np.ndarray | None:
        """The game's latest small frame (BGR); CaptureError if the capture stopped.

        None once the game closed its window: no picture, and nothing to restart."""
        if self._window_gone():
            return None
        if not self.alive():
            raise self._stopped()
        self._follow_window()
        frame = self._frame
        if self._clock() - self._frame_at > STALE_S:
            return None  # an old picture is not the game now
        if frame is None or frame.shape[1] == width:
            return frame
        import cv2

        return cv2.resize(frame, (width, round(frame.shape[0] * width / frame.shape[1])))

    def _follow_window(self) -> None:
        """Start again on the game's window when it is another one now (the splash window
        gave way to the game's), or when no frame came for a while (a window gone)."""
        now = self._clock()
        if now - self._window_checked < WINDOW_CHECK_S:
            return
        self._window_checked = now
        window = self._find_window()
        if window is None or window.minimized or min(window.size) <= 0:
            return  # no picture to take now: nothing to start again on
        moved = window.hwnd != self._hwnd
        if not moved and now - self._frame_at <= STALE_S:
            return
        log.info(
            "capture starts again: %s",
            f"the game's window is another one now ({window.size[0]}x{window.size[1]})"
            if moved
            else f"no frame for {now - self._frame_at:.0f} s",
        )
        with self._lock:
            was = self.recording
            self._close_locked()
            try:
                self._launch()
            except CaptureError as exc:
                self._failure = str(exc)
                raise
            self._failure = None
            self.recording = was

    def latest_frame(self) -> np.ndarray | None:
        """The detector's latest frame as it is (for a look at what is captured), or None."""
        if not self.alive() or self._clock() - self._frame_at > STALE_S:
            return None
        return self._frame

    def start(self) -> None:
        """A match: the buffer is kept for it (the capture starts if it does not run)."""
        with self._lock:
            self.prepare()
            if not self.recording:
                self.recording = True
                self.started_at = self._wall()
                log.info("replay buffer started (built-in)")

    def is_recording(self) -> bool:
        if self._window_gone():  # the game's exit ends the match: its saves are made then
            return self.recording
        if not self.alive():
            raise self._stopped()
        return self.recording

    def stop(self) -> Path | None:
        with self._lock:
            if self.recording:
                log.info("replay buffer stopped (built-in)")
            self.recording = False
        return None

    def lost_recording(self) -> Path | None:
        return None

    def drop(self) -> None:
        """Nothing to let go of (OBS's connection, there)."""

    # --- saving -------------------------------------------------------------------------

    def save_replay(self, timeout_s: float = 20.0) -> Path:
        """Write the last `buffer_s` to a file and return it. CaptureError if it cannot."""
        with self._saving:
            return self._save(timeout_s)

    def _save(self, timeout_s: float) -> Path:
        before = self._segments()
        if not self.alive():  # the window went (a resolution change, the game quit)
            if not before:
                raise CaptureError("захват не идёт")
            pieces = before  # what is on disk is still the last seconds: they are kept
        else:
            done = before[-1].end if before else 0.0
            deadline = self._clock() + timeout_s
            # The piece being written when the save was asked must be in: wait till it is done.
            while True:
                pieces = self._segments()
                if pieces and pieces[-1].end > done:
                    break
                if not self.alive() and pieces:
                    break  # stopped meanwhile: what it wrote is all there is
                if self._clock() >= deadline:
                    raise CaptureError("буфер не дописался")
                self._sleep(0.1)
        chosen = last_seconds(pieces, self.config.builtin.buffer_s)
        assert self.record_dir is not None
        self.record_dir.mkdir(parents=True, exist_ok=True)
        stamp = self._now().strftime("%Y-%m-%d %H-%M-%S")
        path = self.record_dir / f"{REPLAY_PREFIX} {stamp}.mp4"
        n = 1
        while path.exists():
            n += 1
            path = self.record_dir / f"{REPLAY_PREFIX} {stamp} ({n}).mp4"
        joined = self.folder / "saving.ts"  # out of the folder the live clipper looks in
        part = path.with_name(path.name + ".part")
        try:
            with joined.open("wb") as out:
                for seg in chosen:  # MPEG-TS pieces join by simply following each other
                    with (self.folder / seg.name).open("rb") as src:
                        shutil.copyfileobj(src, out, 4 << 20)
            # Cut from MPEG-TS, a clip's picture starts at the keyframe after the cut, up to a
            # second after its sound (a still picture at the start): MP4 has the keyframes
            # indexed, and the cut starts both at the one before.
            try:
                self._remux(joined, part)
                part.replace(path)
            except (OSError, MediaError) as exc:
                log.warning("buffer kept as MPEG-TS, not remuxed: %s", exc)
                part.unlink(missing_ok=True)
                ts = path.with_suffix(".ts")
                while ts.exists():
                    ts = ts.with_name(ts.stem + "_.ts")
                joined.replace(ts)
                path = ts
        except OSError as exc:
            part.unlink(missing_ok=True)
            raise CaptureError(f"буфер не сохранён: {exc}") from exc
        finally:
            joined.unlink(missing_ok=True)
        log.info("buffer saved: %s (%.0f s)", path.name, sum(s.length for s in chosen))
        return path

    def _segments(self) -> list[Segment]:
        """The pieces in the list. ffmpeg writes the list anew after each piece: an empty
        read is likely one in the middle of that, and is tried again."""
        for _ in range(3):
            try:
                pieces = read_segments((self.folder / "list.csv").read_text(encoding="utf-8"))
            except OSError:
                pieces = []
            if pieces:
                return pieces
            self._sleep(0.02)
        return []

    def last_replay(self) -> Path | None:
        """The file the save key saved the buffer to last."""
        return self._last

    # --- the save key -------------------------------------------------------------------

    def _watch_key(self, stop: threading.Event) -> None:
        """The save key ([obs] save_hotkey) saves the buffer, as OBS's hotkey does; the
        live clipper then cuts the last seconds of it. Only while the game is in front."""
        key = self.config.obs.save_key
        vk = VK.get(key or "")
        if vk is None:
            return
        held = False
        while not stop.wait(0.05):
            down = self._key_down(vk) and (self._in_front is None or self._in_front())
            if down and not held and self.recording:
                threading.Thread(target=self._save_by_key, daemon=True).start()
            held = down

    def _save_by_key(self) -> None:
        try:
            # Only these: the clipper knows its own saves, and one of them must not hide a key
            # save it has not seen yet.
            self._last = self.save_replay()
        except ObsError as exc:
            log.warning("save key: %s", exc)

    def _game_window(self) -> Window | None:
        from finals_clipper.game import find_game

        return find_game(self.config.game.process_names).window


class _Silence:
    """Silence at the sound's pace, when the game's sound cannot be had."""

    def __init__(self, sink: Callable[[bytes], object], start: float) -> None:
        self._sink, self._start = sink, start  # start: time.perf_counter()
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        start, written = self._start, 0
        try:
            while not self._stop.wait(0.02):
                if (n := int((time.perf_counter() - start) * RATE) - written) > 0:
                    self._sink(silence(n))
                    written += n
        except (OSError, ValueError):
            return


def _read_exact(stream: IO[bytes], size: int) -> bytes | None:
    chunks: list[bytes] = []
    left = size
    while left:
        chunk = stream.read(left)
        if not chunk:
            return None
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def _key_down(vk: int) -> bool:
    import ctypes

    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
