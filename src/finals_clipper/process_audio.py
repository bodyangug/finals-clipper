"""One process's sound, as Windows plays it (process loopback, Windows 10 2004 and later).

The game's sound only: not the microphone, Discord or music, the way OBS's game capture
takes it. Windows hands the sound over in packets while the process plays something and
sends nothing while it is quiet, so silence is filled in by the clock: the stream stays as
long as the time that passed, and the video and the sound stay together.

The audio is 48 kHz stereo 32-bit float, written to a sink (ffmpeg's stdin) as it comes.
Windows only: the COM calls go through comtypes.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import queue
import sys
import threading
import time
from ctypes import POINTER, byref, c_void_p
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

RATE = 48000
CHANNELS = 2
BLOCK = CHANNELS * 4  # bytes per sample frame: float32 per channel
FFMPEG_FORMAT = ["-f", "f32le", "-ar", str(RATE), "-ac", str(CHANNELS)]
POLL_S = 0.01
# Silence is filled in once the sound is this far behind the clock (packets come every
# ~10 ms while the game plays; a late one must not be taken for a quiet spell).
GAP_S = 0.1
# The stream is never let run ahead of the clock by more than this: what Windows hands over
# late, after its time was filled with silence, is dropped instead of pushing the sound later.
AHEAD_S = 0.03
REPORT_S = 60.0  # how often the sound dropped to keep with the clock is logged


class AudioError(OSError):
    """The process's sound cannot be captured."""


def silence(frames: int) -> bytes:
    return bytes(frames * BLOCK)


class GapFiller:
    """Keeps the written stream as long as the time that passed since `start`.

    `due(now)` is how many silent frames to write before what comes next, so the stream
    does not fall behind the clock while the process is quiet.
    """

    def __init__(
        self, start: float, *, rate: int = RATE, gap_s: float = GAP_S, ahead_s: float = AHEAD_S
    ) -> None:
        self.start, self.rate, self.gap = start, rate, int(gap_s * rate)
        self.ahead = int(ahead_s * rate)
        self.written = 0

    def add(self, frames: int) -> None:
        self.written += frames

    def due(self, now: float) -> int:
        behind = int((now - self.start) * self.rate) - self.written
        # Leave a packet's worth behind: the next packet may be on its way.
        return behind - self.rate // 50 if behind > self.gap else 0

    def lead(self, at: float) -> int:
        """Silent frames to put before a packet whose first sample is from `at`."""
        return max(0, int((at - self.start) * self.rate) - self.written)

    def excess(self, now: float, frames: int) -> int:
        """How many of the `frames` about to be written would put the stream ahead of the
        clock: sound that came after its time was filled with silence. The picture goes by
        the clock and the sound by its length, so each such late packet kept would leave the
        sound that much behind the picture for the rest of the capture (hours)."""
        over = self.written + frames - int((now - self.start) * self.rate) - self.ahead
        return min(frames, max(0, over))


class QueuedSink:
    """Hands chunks to a sink that may block (ffmpeg reads its stdin when it wants to: up
    to a second and more at a time) on its own thread, so the capture never waits.

    Windows keeps only ~200 ms of a capture that is not read: a capture loop held up by a
    blocking write lost the sound, and the clock filled the holes with silence (0.1 s of
    sound, 0.4 s of nothing). Up to `limit_s` of sound waits here; past that the reader is
    taken for gone (the raw sound has no timestamps: dropping some would put it out of step).
    """

    def __init__(self, sink: Callable[[bytes], object], *, limit_s: float = 60.0) -> None:
        self._sink = sink
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._limit = int(limit_s * RATE * BLOCK)
        self._held = 0
        self._lock = threading.Lock()
        self.failed = False
        self._thread = threading.Thread(target=self._run, name="audio-writer", daemon=True)
        self._thread.start()

    def __call__(self, chunk: bytes) -> None:
        with self._lock:
            if self._held + len(chunk) > self._limit:  # nobody reads it any more
                self.failed = True
            if self.failed:
                raise OSError("the sound's reader is gone")
            self._held += len(chunk)
        self._queue.put(chunk)

    def close(self) -> None:
        self._queue.put(None)

    def _run(self) -> None:
        while (chunk := self._queue.get()) is not None:
            with self._lock:
                self._held -= len(chunk)
            try:
                self._sink(chunk)
            except (OSError, ValueError):
                self.failed = True
                return


class ProcessAudio:
    """Captures a process's sound on its own thread and writes it to `sink`.

    `sink` gets bytes (48 kHz stereo f32le); a sink that fails (ffmpeg gone) ends the
    capture. Once started, the stream never stops while the capture runs: the process
    going quiet or away gives silence.
    """

    def __init__(
        self,
        pid: int,
        sink: Callable[[bytes], object],
        *,
        clock: Callable[[], float] = time.perf_counter,
        start: float | None = None,
    ) -> None:
        """`start`: the `clock` time of the stream's first sample (the picture's time 0);
        the sound before the first packet is silence. None: the first packet's."""
        self.pid, self._sink, self._clock = pid, sink, clock
        self._start = start
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    def start(self, timeout_s: float = 5.0) -> None:
        """Start capturing; AudioError if Windows will not hand the sound over."""
        self._thread = threading.Thread(target=self._run, name="process-audio", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout_s):
            self.error = self.error or "no answer from Windows audio"
        if self.error:
            self.stop()
            raise AudioError(self.error)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def _run(self) -> None:
        try:
            if "comtypes" not in sys.modules:  # its import sets up COM for the thread
                sys.coinit_flags = 0  # type: ignore[attr-defined]  # as multithreaded
            import comtypes

            com: Any = comtypes
            with contextlib.suppress(OSError):  # this thread set up already
                com.CoInitializeEx(com.COINIT_MULTITHREADED)
        except Exception as exc:
            self.error = f"COM: {exc}"
            self._ready.set()
            return
        try:
            client, capture = _open(self.pid)
            client.Start()
        except Exception as exc:
            self.error = f"process loopback: {exc}"
            self._ready.set()
            return
        self._ready.set()
        gaps = GapFiller(self._clock() if self._start is None else self._start)
        first = self._start is not None
        dropped, reported = 0, self._clock()
        try:
            while not self._stop.is_set():
                while (frames := capture.GetNextPacketSize()) > 0:
                    data, frames, flags, _, qpc = capture.GetBuffer()
                    chunk = (
                        silence(frames)
                        if flags & _SILENT or not data
                        else ctypes.string_at(data, frames * BLOCK)
                    )
                    capture.ReleaseBuffer(frames)
                    if first:  # silence from the start till this packet's first sample
                        first = False
                        at = qpc * 1e-7 if qpc and self._clock is time.perf_counter else None
                        if lead := gaps.lead(self._clock() if at is None else at):
                            self._write(silence(lead), gaps, lead)
                    if over := gaps.excess(self._clock(), frames):
                        dropped += over
                        chunk, frames = chunk[over * BLOCK :], frames - over
                    if frames:
                        self._write(chunk, gaps, frames)
                if dropped and self._clock() - reported >= REPORT_S:
                    log.info(
                        "process audio: %d ms came late and was dropped to keep with the picture",
                        dropped * 1000 // RATE,
                    )
                    dropped, reported = 0, self._clock()
                if missing := gaps.due(self._clock()):
                    self._write(silence(missing), gaps, missing)
                time.sleep(POLL_S)
        except _SinkGoneError as exc:  # ffmpeg is gone: the capture ends
            log.info("process audio stopped: %s", exc.__cause__)
            return
        except Exception:  # Windows took the sound away (a device change): silence from here
            log.exception("process audio failed: silence instead")
        finally:
            with contextlib.suppress(Exception):
                client.Stop()
        self._silence(gaps)

    def _silence(self, gaps: GapFiller) -> None:
        """Silence at the clock's pace till `stop`: the picture goes on, so must the sound."""
        try:
            while not self._stop.wait(POLL_S * 5):
                if missing := gaps.due(self._clock()):
                    self._write(silence(missing), gaps, missing)
        except _SinkGoneError:
            pass

    def _write(self, chunk: bytes, gaps: GapFiller, frames: int) -> None:
        try:
            self._sink(chunk)
        except (OSError, ValueError) as exc:
            raise _SinkGoneError from exc
        gaps.add(frames)


class _SinkGoneError(Exception):
    """The sink refused a chunk: whoever read the sound is gone."""


# --- Windows audio COM -----------------------------------------------------------------------

_SILENT = 0x2  # AUDCLNT_BUFFERFLAGS_SILENT
_LOOPBACK = 0x00020000
_AUTOCONVERTPCM = 0x80000000
_SRC_DEFAULT_QUALITY = 0x08000000
_VT_BLOB = 65
_PROCESS_LOOPBACK = 1  # AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
_INCLUDE_TREE = 0  # PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
_BUFFER_HNS = 2_000_000  # 200 ms, in 100 ns units


def _open(pid: int) -> tuple[Any, Any]:
    """An IAudioClient on the process's sound and its IAudioCaptureClient, started not."""
    com = _com()
    params = com.LoopbackParams(_PROCESS_LOOPBACK, pid, _INCLUDE_TREE)
    variant = com.PropVariant(vt=_VT_BLOB)
    variant.blob.cbSize = ctypes.sizeof(params)
    variant.blob.pBlobData = ctypes.cast(ctypes.pointer(params), c_void_p)
    handler = com.Handler()
    op = POINTER(com.IActivateAudioInterfaceAsyncOperation)()
    com.activate(
        "VAD\\Process_Loopback",
        byref(com.IAudioClient._iid_),
        byref(variant),
        handler.QueryInterface(com.IActivateAudioInterfaceCompletionHandler),
        byref(op),
    )
    if not handler.done.wait(5) or handler.client is None:
        raise AudioError(f"not activated ({handler.error:#x})")
    client = handler.client
    fmt = com.WaveFormat(3, CHANNELS, RATE, RATE * BLOCK, BLOCK, 32, 0)  # IEEE float
    flags = _LOOPBACK | _AUTOCONVERTPCM | _SRC_DEFAULT_QUALITY
    client.Initialize(0, flags, _BUFFER_HNS, 0, byref(fmt), None)
    service = client.GetService(byref(com.IAudioCaptureClient._iid_))
    return client, service.QueryInterface(com.IAudioCaptureClient)


def _com() -> Any:
    """The COM declarations, made on first use (comtypes is Windows only)."""
    if sys.platform != "win32":
        raise AudioError("process audio capture is Windows only")
    from finals_clipper import _audio_com

    return _audio_com
