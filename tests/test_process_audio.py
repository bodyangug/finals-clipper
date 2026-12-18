"""The game's sound: its writer thread and the capture loop, with Windows' side stood in."""

from __future__ import annotations

import sys
import threading
import time
from typing import Any

import pytest

from finals_clipper import process_audio
from finals_clipper.process_audio import BLOCK, RATE, ProcessAudio, QueuedSink, silence


def test_a_slow_reader_does_not_hold_up_the_capture() -> None:
    got: list[bytes] = []
    release = threading.Event()

    def sink(chunk: bytes) -> None:
        release.wait(2)  # ffmpeg reads its stdin when it wants to
        got.append(chunk)

    queued = QueuedSink(sink)
    started = time.perf_counter()
    for i in range(5):
        queued(bytes([i]) * BLOCK)
    assert time.perf_counter() - started < 0.5  # nothing waited for the reader
    release.set()
    queued.close()
    queued._thread.join(2)
    assert [c[0] for c in got] == [0, 1, 2, 3, 4]  # all of it, in order
    assert not queued.failed


def test_a_reader_gone_or_far_behind_fails_the_sink() -> None:
    def broken(chunk: bytes) -> None:
        raise BrokenPipeError

    queued = QueuedSink(broken)
    queued(silence(10))
    queued._thread.join(2)
    assert queued.failed
    with pytest.raises(OSError):
        queued(silence(10))

    stuck = threading.Event()
    behind = QueuedSink(lambda chunk: stuck.wait(2), limit_s=0.01)  # 480 frames
    behind(silence(400))
    with pytest.raises(OSError):
        behind(silence(400))  # more waiting than the limit: nobody reads it any more
    assert behind.failed
    stuck.set()


class FakeCapture:
    """Windows' capture client: `packets` silent packets, then (if `fail`) an error."""

    def __init__(self, packets: int, frames: int = 480, *, fail: bool = False) -> None:
        self.packets, self.frames, self.fail = packets, frames, fail
        self.released = 0

    def GetNextPacketSize(self) -> int:  # noqa: N802 - COM names
        if self.packets:
            return self.frames
        if self.fail:
            raise OSError("the device is gone")
        return 0

    def GetBuffer(self) -> tuple[Any, int, int, None, None]:  # noqa: N802
        self.packets -= 1
        return None, self.frames, process_audio._SILENT, None, None

    def ReleaseBuffer(self, frames: int) -> None:  # noqa: N802
        self.released += frames


class FakeClient:
    def __init__(self) -> None:
        self.running = False

    def Start(self) -> None:  # noqa: N802
        self.running = True

    def Stop(self) -> None:  # noqa: N802
        self.running = False


def capture(monkeypatch: pytest.MonkeyPatch, fake: FakeCapture) -> tuple[FakeClient, list[int]]:
    client = FakeClient()
    monkeypatch.setattr(process_audio, "_open", lambda pid: (client, fake))
    sizes: list[int] = []
    return client, sizes


@pytest.mark.skipif(sys.platform != "win32", reason="Windows audio (COM)")
def test_the_sound_goes_on_as_silence_when_windows_takes_it_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeCapture(3, fail=True)
    client, sizes = capture(monkeypatch, fake)
    audio = ProcessAudio(1234, lambda chunk: sizes.append(len(chunk)))
    started = time.perf_counter()
    audio.start()
    time.sleep(0.5)
    audio.stop()
    elapsed = time.perf_counter() - started
    assert sizes[:3] == [480 * BLOCK] * 3 and fake.released == 3 * 480
    assert not client.running  # stopped when it failed
    # After the failure the stream still keeps up with the clock: the video goes on.
    written = sum(sizes) / BLOCK / RATE
    assert elapsed - 0.25 < written <= elapsed + 0.05


@pytest.mark.skipif(sys.platform != "win32", reason="Windows audio (COM)")
def test_the_capture_ends_when_its_reader_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCapture(10_000)
    client, _ = capture(monkeypatch, fake)
    calls: list[int] = []

    def sink(chunk: bytes) -> None:
        calls.append(len(chunk))
        if len(calls) == 2:
            raise BrokenPipeError

    audio = ProcessAudio(1234, sink)
    audio.start()
    assert audio._thread is not None
    audio._thread.join(2)
    assert not audio._thread.is_alive()  # ended by itself, no stop needed
    assert len(calls) == 2 and not client.running


class LateCapture(FakeCapture):
    """Quiet, then a burst of sound Windows held back: packets come only after `at`."""

    def __init__(self, packets: int, at: float) -> None:
        super().__init__(packets)
        self.at = at

    def GetNextPacketSize(self) -> int:  # noqa: N802
        return super().GetNextPacketSize() if time.perf_counter() >= self.at else 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows audio (COM)")
def test_sound_held_back_never_puts_the_stream_ahead_of_the_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = LateCapture(40, at=time.perf_counter() + 0.4)  # 0.4 s quiet, then 0.4 s at once
    client = FakeClient()
    monkeypatch.setattr(process_audio, "_open", lambda pid: (client, fake))
    ahead: list[float] = []  # how far the stream ran ahead of the clock, at each write
    written = 0
    started = 0.0

    def sink(chunk: bytes) -> None:
        nonlocal written
        written += len(chunk) // BLOCK
        ahead.append(written / RATE - (time.perf_counter() - started))

    audio = ProcessAudio(1234, sink)
    started = time.perf_counter()
    audio.start()
    time.sleep(0.7)
    audio.stop()
    assert fake.released == 40 * 480  # all of it taken from Windows...
    assert max(ahead) <= 0.05  # ...but never let run ahead of the picture


@pytest.mark.skipif(sys.platform != "win32", reason="Windows audio (COM)")
def test_the_stream_starts_at_the_capture_launch_not_at_the_first_sound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeCapture(1)
    _, sizes = capture(monkeypatch, fake)
    launched = time.perf_counter() - 0.3  # the picture's time 0, 0.3 s before the sound
    audio = ProcessAudio(1234, lambda chunk: sizes.append(len(chunk)), start=launched)
    audio.start()
    time.sleep(0.05)
    audio.stop()
    lead = sizes[0] // BLOCK / RATE
    assert 0.29 <= lead <= 0.4  # silence for the time before the first packet...
    assert sizes[1] == 480 * BLOCK  # ...then the packet
