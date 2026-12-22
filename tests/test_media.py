from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from conftest import h264
from finals_clipper.media import (
    MediaError,
    PixelRegion,
    Runner,
    copy_cut_args,
    cut_copy,
    probe,
)


def fake_runner(
    stdout: bytes = b"", returncode: int = 0, stderr: bytes = b""
) -> tuple[list[list[str]], Runner]:
    calls: list[list[str]] = []

    def run(
        args: Sequence[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(args))
        return subprocess.CompletedProcess(list(args), returncode, stdout, stderr)

    return calls, run


def test_probe_parses_ffprobe_json() -> None:
    payload = {
        "streams": [
            {"width": 2560, "height": 1440, "avg_frame_rate": "60000/1001", "codec_name": "h264"}
        ],
        "format": {"duration": "1234.5"},
    }
    calls, run = fake_runner(json.dumps(payload).encode())
    info = probe(Path("match.mkv"), ffprobe="ffprobe", run=run)
    assert (info.width, info.height, info.codec) == (2560, 1440, "h264")
    assert info.fps == pytest.approx(59.94, abs=0.01)
    assert info.duration_s == 1234.5
    assert calls[0][-1] == "match.mkv"


def test_probe_errors() -> None:
    _, failing = fake_runner(returncode=1, stderr=b"line1\nNo such file")
    with pytest.raises(MediaError, match="No such file"):
        probe(Path("x.mkv"), ffprobe="ffprobe", run=failing)
    _, no_video = fake_runner(json.dumps({"streams": [], "format": {}}).encode())
    with pytest.raises(MediaError, match="no readable video"):
        probe(Path("x.mkv"), ffprobe="ffprobe", run=no_video)


def test_pixel_region_validation() -> None:
    region = PixelRegion(10, 20, 110, 70)
    assert (region.width, region.height) == (100, 50)
    with pytest.raises(ValueError):
        PixelRegion(10, 10, 10, 20)


def test_copy_cut_is_lossless_and_never_overwrites() -> None:
    args = copy_cut_args("ffmpeg", Path("in.mkv"), Path("out.mp4"), 10.0, 25.5)
    assert args[args.index("-ss") + 1] == "10.000"
    assert args[args.index("-t") + 1] == "15.500"
    assert args[args.index("-c") + 1] == "copy"
    assert "-n" in args and "-y" not in args
    assert args.index("-ss") < args.index("-i")  # fast input seeking
    with pytest.raises(ValueError):
        copy_cut_args("ffmpeg", Path("a"), Path("b"), 5, 5)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_cut_starts_at_the_keyframe_before_and_ends_where_asked(tmp_path: Path) -> None:
    src, dest = tmp_path / "buffer.mp4", tmp_path / "day" / "clip.mp4"
    args = [
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=10",
        "-f", "lavfi", "-i", "sine=duration=10", "-c:v", h264(), "-g", "60",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src),
    ]  # fmt: skip
    subprocess.run(args, check=True)
    started = cut_copy(src, dest, 5.0, 8.0)
    assert started == pytest.approx(4.0, abs=0.05)  # a keyframe every 2 s
    assert probe(dest).duration_s == pytest.approx(8.0 - 4.0, abs=0.2)
    with pytest.raises(MediaError, match="could not cut"):
        cut_copy(tmp_path / "gone.mp4", tmp_path / "x.mp4", 0.0, 1.0)


def test_a_hung_tool_is_stopped_and_fails() -> None:
    import subprocess
    import sys
    import time

    from finals_clipper.media import run_tool

    started = time.monotonic()
    done = run_tool([sys.executable, "-c", "import time; time.sleep(30)"], timeout_s=0.5)
    assert done.returncode == -1 and b"timed out" in done.stderr
    assert time.monotonic() - started < 10
    with pytest.raises(subprocess.CalledProcessError):
        run_tool([sys.executable, "-c", "import time; time.sleep(30)"], timeout_s=0.5, check=True)
