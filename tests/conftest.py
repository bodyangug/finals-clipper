from __future__ import annotations

import functools
import shutil
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta

import pytest

from finals_clipper.events import EventType, GameEvent, Timestamp

# 2026-12-11 16:20:05 local time, so the expected clip names are easy to read in tests.
BASE_WALL = datetime(2026, 12, 11, 16, 20, 5)


@pytest.fixture(autouse=True)
def no_real_obs_files(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests never read or write this machine's OBS settings, nor find its OBS."""
    from finals_clipper import obs_setup

    root = tmp_path_factory.mktemp("obs-studio")
    monkeypatch.setattr(obs_setup, "default_root", lambda: root)
    monkeypatch.setattr(obs_setup, "find_obs_exe", lambda exe: exe if exe.is_file() else None)
    monkeypatch.setattr(obs_setup, "obs_running", lambda: [])


@pytest.fixture(autouse=True)
def russian(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Tests read the app's own (Russian) texts, whatever this Windows' language."""
    from finals_clipper import i18n

    monkeypatch.setattr(i18n, "system_language", lambda: "ru")
    i18n.set_language("ru")
    yield
    i18n.set_language("ru")


@functools.cache
def h264() -> str:
    """An H.264 encoder for test videos: libx264 (GPL ffmpeg) or libopenh264 (the LGPL one).

    The exe comes with an LGPL ffmpeg, so the tests must pass with either on PATH.
    """
    exe = shutil.which("ffmpeg")
    if exe is None:
        return "libx264"
    listed = subprocess.run(
        [exe, "-hide_banner", "-encoders"], capture_output=True, check=False
    ).stdout.decode("utf-8", "replace")
    return "libx264" if " libx264 " in listed else "libopenh264"


MakeTs = Callable[[float], Timestamp]
MakeEvent = Callable[..., GameEvent]


def ts(seconds: float) -> Timestamp:
    """A timestamp `seconds` after the test epoch, on both clocks."""
    return Timestamp(mono=1000.0 + seconds, wall=BASE_WALL + timedelta(seconds=seconds))


@pytest.fixture
def make_ts() -> MakeTs:
    return ts


@pytest.fixture
def make_event() -> MakeEvent:
    def factory(
        seconds: float, kind: EventType = EventType.ELIMINATION, confidence: float = 0.9
    ) -> GameEvent:
        return GameEvent(kind=kind, at=ts(seconds), confidence=confidence)

    return factory
