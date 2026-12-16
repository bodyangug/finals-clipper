from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from conftest import h264
from finals_clipper import share
from finals_clipper.media import VideoInfo, probe
from finals_clipper.share import DISCORD_LIMIT, ShareError, for_discord, plan

if TYPE_CHECKING:
    from collections.abc import Sequence


def info(duration: float, height: int = 1440, fps: float = 60) -> VideoInfo:
    return VideoInfo(
        width=height * 16 // 9, height=height, duration_s=duration, fps=fps, codec="av1"
    )


def test_shorter_clips_get_a_bigger_picture() -> None:
    short, usual, long = plan(info(12)), plan(info(30)), plan(info(75))
    assert (short.height, short.fps) == (1080, 60)
    assert (usual.height, usual.fps) == (720, 60)
    assert long.height <= 540 and long.fps == 30
    assert plan(info(10, height=720)).height == 720  # never scaled up
    for p, length in ((short, 12), (usual, 30), (long, 75)):
        assert (p.video_kbps + share.AUDIO_KBPS) * length / 8 * 1000 <= share.DISCORD_TARGET
    with pytest.raises(ShareError, match="слишком длинный"):
        plan(info(400))


def test_the_encoder_is_the_first_one_that_works(monkeypatch: pytest.MonkeyPatch) -> None:
    tried: list[str] = []

    def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        enc = args[args.index("-c:v") + 1]
        tried.append(enc)
        return subprocess.CompletedProcess(args, 0 if enc == "h264_amf" else 1, b"", b"")

    monkeypatch.setattr(share, "_run", run)
    share.h264_encoder.cache_clear()
    try:
        assert share.h264_encoder("ffmpeg-test") == "h264_amf"
        assert tried == ["h264_nvenc", "h264_qsv", "h264_amf"]
    finally:
        share.h264_encoder.cache_clear()


def test_an_overshoot_is_encoded_again_lower(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"x" * 50_000_000)
    monkeypatch.setattr(share, "probe", lambda path, **kw: info(30))
    rates: list[int] = []

    def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        kbps = int(args[args.index("-b:v") + 1].removesuffix("k"))
        rates.append(kbps)
        Path(args[-1]).write_bytes(b"x" * (12_000_000 if len(rates) == 1 else 9_000_000))
        return subprocess.CompletedProcess(args, 0, b"", b"")

    out = for_discord(clip, tmp_path / "Discord", ffmpeg="ffmpeg", run=run, encoder="libx264")
    assert out == tmp_path / "Discord" / "clip.mp4" and out.stat().st_size == 9_000_000
    assert len(rates) == 2 and rates[1] < rates[0]
    assert [p.name for p in out.parent.iterdir()] == ["clip.mp4"]  # no .part left
    assert for_discord(clip, out.parent, run=run) == out and len(rates) == 2  # made once


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no ffmpeg")
def test_a_real_clip_fits_discord(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=60:d=4",
         "-f", "lavfi", "-i", "sine=d=4", "-c:v", h264(), "-b:v", "40M", "-c:a", "aac",
         "-shortest", str(clip)],
        check=True,
    )  # fmt: skip
    out = for_discord(clip, tmp_path / "Discord")
    assert out.stat().st_size <= DISCORD_LIMIT and out != clip
    got = probe(out)
    assert got.codec == "h264" and abs(got.duration_s - 4) < 0.2


def test_the_key_overlay_goes_on_a_copy_of_its_own(tmp_path: Path) -> None:
    clip = tmp_path / "2026-12-16" / "clip.mp4"
    clip.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=60:d=2",
         "-c:v", h264(), str(clip)],
        check=True,
    )  # fmt: skip
    changes = [(0.0, "W", True), (1.0, "W", False), (1.0, "LMB", True)]
    out = for_discord(clip, tmp_path / "Discord", keys=share.Keys(changes, "bottom-left"))
    # Beside the plain copy, not instead of it; named with its day (times repeat across days).
    assert out.name == "2026-12-16_clip.keys.mp4"
    got = probe(out)
    assert got.codec == "h264" and abs(got.duration_s - 2) < 0.2
    # A small h264 clip is shared as it is, but not when the overlay goes on it.
    assert for_discord(clip, tmp_path / "Discord") == clip


def test_overlay_args_feed_the_frames_on_stdin() -> None:
    p = plan(info(10), 9_000_000)
    args = share.discord_args("ffmpeg", Path("a.mkv"), Path("b.mp4"), p, "h264_nvenc",
                              ((400, 194), (32, 500)))  # fmt: skip
    assert args[args.index("-s") + 1] == "400x194" and "pipe:0" in args
    graph = args[args.index("-filter_complex") + 1]
    assert "overlay=32:500" in graph and "-vf" not in args
