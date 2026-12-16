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
    VideoInfo,
    copy_cut_args,
    gpu_decoder,
    preview_args,
    probe,
    render_preview,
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


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_probe_reads_a_recording_cut_off_mid_write(tmp_path: Path) -> None:
    """OBS killed while recording: the mkv has no duration, but its frames are readable."""
    # Written to a pipe, as a live recording is: the muxer cannot go back to fill in the
    # duration. Then cut off mid-cluster, as when OBS is killed.
    args = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=6",
        "-c:v", h264(), "-preset", "ultrafast", "-g", "30", "-f", "matroska", "pipe:1",
    ]  # fmt: skip
    data = subprocess.run(args, check=True, capture_output=True).stdout
    cut = tmp_path / "cut.mkv"
    cut.write_bytes(data[: len(data) * 2 // 3])
    info = probe(cut)
    assert (info.width, info.height) == (320, 240)
    assert 2.0 < info.duration_s < 5.9


def test_pixel_region_validation() -> None:
    region = PixelRegion(10, 20, 110, 70)
    assert (region.width, region.height) == (100, 50)
    with pytest.raises(ValueError):
        PixelRegion(10, 10, 10, 20)


def test_pixel_region_even_contains_the_original() -> None:
    assert PixelRegion(973, 893, 1434, 1066).even() == PixelRegion(972, 892, 1434, 1066)
    assert PixelRegion(10, 20, 110, 70).even() == PixelRegion(10, 20, 110, 70)
    assert PixelRegion(1, 1, 2, 2).even() == PixelRegion(0, 0, 2, 2)


def test_copy_cut_is_lossless_and_never_overwrites() -> None:
    args = copy_cut_args("ffmpeg", Path("in.mkv"), Path("out.mp4"), 10.0, 25.5)
    assert args[args.index("-ss") + 1] == "10.000"
    assert args[args.index("-t") + 1] == "15.500"
    assert args[args.index("-c") + 1] == "copy"
    assert "-n" in args and "-y" not in args
    assert args.index("-ss") < args.index("-i")  # fast input seeking
    with pytest.raises(ValueError):
        copy_cut_args("ffmpeg", Path("a"), Path("b"), 5, 5)


def test_preview_is_frame_accurate_h264() -> None:
    args = preview_args("ffmpeg", Path("in.mkv"), Path("out.mp4"), 3.0, 9.0, "libx264")
    assert args[args.index("-c:v") + 1] == "libx264"
    assert "-crf" in args
    nvenc = preview_args("ffmpeg", Path("in.mkv"), Path("out.mp4"), 3.0, 9.0, "h264_nvenc")
    assert "-cq" in nvenc


def test_render_preview_falls_back_to_next_encoder(tmp_path: Path) -> None:
    calls: list[str] = []

    def run(
        args: Sequence[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        encoder = args[list(args).index("-c:v") + 1]
        calls.append(encoder)
        code = 1 if encoder == "h264_nvenc" else 0
        return subprocess.CompletedProcess(list(args), code, b"", b"No NVENC capable devices")

    used = render_preview(
        Path("in.mkv"), tmp_path / "seg" / "001.mp4", 0, 5, ffmpeg="ffmpeg", run=run
    )
    assert used == "libx264"
    assert calls == ["h264_nvenc", "libx264"]
    assert (tmp_path / "seg").is_dir()


def test_render_preview_reports_all_failures(tmp_path: Path) -> None:
    _, failing = fake_runner(returncode=1, stderr=b"boom")
    with pytest.raises(MediaError, match="h264_nvenc: boom; libx264: boom"):
        render_preview(Path("in.mkv"), tmp_path / "x.mp4", 0, 5, ffmpeg="ffmpeg", run=failing)


def test_gpu_decoder_is_tried_once_per_recording(tmp_path: Path) -> None:
    video = tmp_path / "rec.mkv"
    h264 = VideoInfo(2560, 1440, 60.0, 60.0, "h264")
    calls, works = fake_runner()
    assert gpu_decoder(video, h264, ffmpeg="ffmpeg-ok", run=works) == "h264_cuvid"
    assert gpu_decoder(video, h264, ffmpeg="ffmpeg-ok", run=works) == "h264_cuvid"
    assert len(calls) == 1 and calls[0][calls[0].index("-c:v") + 1] == "h264_cuvid"

    _, fails = fake_runner(returncode=1)
    assert gpu_decoder(video, h264, ffmpeg="ffmpeg-no-gpu", run=fails) is None  # CPU then
    mpeg4 = VideoInfo(1280, 720, 60.0, 30.0, "mpeg4")
    assert gpu_decoder(video, mpeg4, ffmpeg="ffmpeg-ok", run=works) is None
    assert gpu_decoder(video, None, ffmpeg="ffmpeg-ok", run=works) is None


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
