from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from conftest import h264
from finals_clipper.config import ClipEncode
from finals_clipper.encode import Encoded, encode_args, encode_clip, encode_pending, pending_clips
from finals_clipper.events import EventType
from finals_clipper.media import MediaError, probe
from finals_clipper.process import ClipSidecar, read_sidecars

if TYPE_CHECKING:
    from collections.abc import Callable

WHEN = datetime(2026, 12, 13, 20, 0, 0)
AV1 = ClipEncode(codec="av1_nvenc", cq=34)


def nvenc(codec: str) -> bool:
    """The GPU encoder works here (an NVIDIA card and an ffmpeg built with it)."""
    if shutil.which("ffmpeg") is None:
        return False
    tiny = ["-f", "lavfi", "-i", "color=black:s=256x144:d=0.1", "-c:v", codec, "-f", "null", "-"]
    return subprocess.run(["ffmpeg", "-v", "error", *tiny], capture_output=True).returncode == 0


def make_clip(folder: Path, name: str, data: bytes = b"x" * 1000) -> Path:
    clip = folder / name
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(data)
    ClipSidecar(
        clip=clip.name, created_at=WHEN, recorded_at=WHEN, score=10,
        counts={EventType.ELIMINATION: 1}, source="rec.mkv", source_start_s=0,
        source_end_s=5, planned_start_s=0, events=[],
    ).save(clip.with_suffix(".json"))  # fmt: skip
    return clip


def test_encode_args() -> None:
    args = encode_args("ffmpeg", Path("a.mp4"), Path("b.mp4"), AV1, 60.0)
    assert args[args.index("-c:v") + 1] == "av1_nvenc" and args[args.index("-cq") + 1] == "34"
    assert args[args.index("-g") + 1] == "120"  # a keyframe every 2 s at 60 fps
    assert args[args.index("-c:a") + 1] == "copy" and "+faststart" in args
    h264 = encode_args("ffmpeg", Path("a.mkv"), Path("b.mkv"), ClipEncode(codec="h264_nvenc"), 30)
    assert "high" in h264 and "+faststart" not in h264  # mkv has no moov atom to move


def fake_encode(after: Callable[[int], int]) -> Callable[..., Encoded]:
    def encode(clip: Path, sidecar_path: Path, sidecar: ClipSidecar, enc: ClipEncode) -> Encoded:
        before = clip.stat().st_size
        size = after(before)
        if size < before:
            clip.write_bytes(b"y" * size)
        sidecar.encoded, sidecar.original_bytes = enc.label, before
        sidecar.save(sidecar_path)
        return Encoded(clip, before, min(size, before))

    return encode


def test_a_pass_encodes_each_clip_once_and_stops_when_the_game_starts(tmp_path: Path) -> None:
    for i in range(4):
        make_clip(tmp_path / "2026-12-13", f"clip{i}.mp4")
    (tmp_path / "2026-12-13" / "clip3.mp4").unlink()  # a sidecar whose clip was deleted
    assert encode_pending(tmp_path, ClipEncode()).encoded == 0  # type: ignore[union-attr]
    assert len(pending_clips(tmp_path)) == 3  # "copy": nothing touched

    looks: list[int] = []

    def game_starts_after_two() -> bool:
        looks.append(1)
        return len(looks) > 2

    done = encode_pending(
        tmp_path, AV1, stop=game_starts_after_two, encode=fake_encode(lambda b: b // 5)
    )
    assert done is not None and (done.encoded, done.stopped, done.saved_bytes) == (2, True, 1600)
    done = encode_pending(tmp_path, AV1, encode=fake_encode(lambda b: b // 5))
    assert done is not None and done.encoded == 1  # only the one left
    assert pending_clips(tmp_path) == []
    marks = {s.clip: (s.encoded, s.original_bytes) for _, s in read_sidecars(tmp_path)}
    assert marks["clip0.mp4"] == ("av1_nvenc cq34", 1000)


def test_a_clip_that_would_grow_is_kept_and_failures_are_counted(tmp_path: Path) -> None:
    make_clip(tmp_path, "small.mp4")
    make_clip(tmp_path, "broken.mp4")

    def encode(clip: Path, *args: object) -> Encoded:
        if clip.name == "broken.mp4":
            raise MediaError("no video stream")
        return fake_encode(lambda b: b * 2)(clip, *args)

    done = encode_pending(tmp_path, AV1, encode=encode)
    assert done is not None and (done.encoded, done.kept, done.failed) == (0, 1, 1)
    assert (tmp_path / "small.mp4").read_bytes() == b"x" * 1000
    assert [s.clip for _, s in pending_clips(tmp_path)] == ["broken.mp4"]  # tried again later


@pytest.mark.skipif(not nvenc("av1_nvenc"), reason="no NVENC AV1 encoder here")
def test_a_real_clip_gets_smaller_and_keeps_its_length(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    fat = ["-qp", "5"] if h264() == "libx264" else ["-b:v", "20M"]  # a bitrate like OBS's
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=60:d=3",
            "-f", "lavfi", "-i", "sine=d=3", "-c:v", h264(), *fat, "-c:a", "aac",
            "-shortest", str(clip),
        ],
        check=True,
    )  # fmt: skip
    make_clip(tmp_path, "clip.mp4", clip.read_bytes())
    [(sidecar_path, sidecar)] = list(read_sidecars(tmp_path))
    result = encode_clip(clip, sidecar_path, sidecar, AV1)
    assert result.after < result.before / 3 and not result.kept
    info = probe(clip)
    assert info.codec == "av1" and abs(info.duration_s - 3.0) < 0.1
    assert [p.name for p in tmp_path.iterdir()] == ["clip.json", "clip.mp4"]  # no leftovers
    [(_, marked)] = list(read_sidecars(tmp_path))
    assert marked.encoded == "av1_nvenc cq34" and marked.original_bytes == result.before


def test_one_pass_per_folder_across_processes(tmp_path: Path) -> None:
    make_clip(tmp_path, "clip.mp4")
    script = (
        "import sys, time\nfrom pathlib import Path\n"
        "from finals_clipper.encode import folder_lock\n"
        "with folder_lock(Path(sys.argv[1])) as mine:\n"
        "    print(mine, flush=True); time.sleep(3)\n"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)], stdout=subprocess.PIPE, text=True
    )
    assert other.stdout is not None and other.stdout.readline().strip() == "True"
    try:
        assert encode_pending(tmp_path, AV1, encode=fake_encode(lambda b: b // 5)) is None
    finally:
        other.wait()
    done = encode_pending(tmp_path, AV1, encode=fake_encode(lambda b: b // 5))
    assert done is not None and done.encoded == 1  # the other process let go
