from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from conftest import h264
from finals_clipper import encode
from finals_clipper.clip_files import ClipSidecar, read_sidecars
from finals_clipper.config import ClipEncode
from finals_clipper.encode import (
    Encoded,
    encode_args,
    encode_clip,
    encode_pending,
    pending_clips,
    quality,
    resolve,
)
from finals_clipper.events import EventType
from finals_clipper.media import MediaError, probe

if TYPE_CHECKING:
    from collections.abc import Callable

WHEN = datetime(2026, 12, 13, 20, 0, 0)
AV1 = ClipEncode(codec="av1_nvenc", cq=34)


@pytest.fixture(autouse=True)
def every_clip_is_worth_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in clips are tiny; a real one this small is left as it was cut."""
    monkeypatch.setattr(encode, "COMPACT_MBIT_S", 0.0)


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


def test_each_gpu_gets_its_own_options_at_the_same_quality() -> None:
    def opts(codec: str) -> list[str]:
        return encode.video_args(ClipEncode(codec=codec, cq=34), 60)  # type: ignore[arg-type]

    hevc = opts("hevc_nvenc")
    assert hevc[hevc.index("-cq") + 1] == "26" and "-maxrate" in hevc  # no ~22 Mbit/s cap
    assert "-maxrate" not in opts("av1_nvenc")
    qsv = opts("h264_qsv")
    assert qsv[qsv.index("-global_quality") + 1] == "28" and "high" in qsv
    amf = opts("hevc_amf")
    assert amf[amf.index("-qp_i") + 1] == "26" and "-qp_b" in amf
    assert quality(ClipEncode(codec="h264_nvenc", cq=5)) == 1  # never below the scale


def test_auto_takes_the_first_encoder_that_works(monkeypatch: pytest.MonkeyPatch) -> None:
    tried: list[str] = []

    def test_encode(args: list[str]) -> bool:
        codec = args[args.index("-c:v") + 1]
        tried.append(codec)
        return codec in ("hevc_qsv", "h264_nvenc")

    monkeypatch.setattr(encode, "_run_test", test_encode)
    encode._AUTO.clear()
    try:
        found = resolve(ClipEncode(codec="auto", cq=30), ffmpeg="ffmpeg")
        assert found is not None and found.codec == "hevc_qsv" and found.cq == 30
        assert tried == ["av1_nvenc", "hevc_nvenc", "hevc_amf", "hevc_qsv"]
        assert found.label == "hevc_qsv cq30"
        monkeypatch.setattr(encode, "_run_test", lambda args: False)
        encode._AUTO.clear()
        assert resolve(ClipEncode(codec="auto"), ffmpeg="ffmpeg") is None  # kept as cut
        assert resolve(AV1, ffmpeg="ffmpeg") is AV1  # a chosen encoder is not tested
    finally:
        encode._AUTO.clear()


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
    fat = ["-qp", "5"] if h264() == "libx264" else ["-b:v", "20M"]  # a high bitrate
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


def test_a_clip_ffmpeg_keeps_failing_on_is_left_as_cut(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=1",
         "-c:v", h264(), str(clip)],
        check=True,
    )  # fmt: skip
    make_clip(tmp_path, "clip.mp4", clip.read_bytes())
    bad = ClipEncode(codec="hevc_amf", cq=34, preset="p6")
    bad_args = encode.encode_args

    def broken(ffmpeg: str, src: Path, dest: Path, enc: ClipEncode, fps: float) -> list[str]:
        return [*bad_args(ffmpeg, src, dest, enc, fps)[:-1], "-bogus_option", "1", str(dest)]

    for _ in range(2):
        [(sidecar_path, sidecar)] = pending_clips(tmp_path, bad)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(encode, "encode_args", broken)
            with pytest.raises(MediaError, match="could not encode"):
                encode_clip(clip, sidecar_path, sidecar, bad)
    assert pending_clips(tmp_path, bad) == []  # given up with this encoding...
    assert len(pending_clips(tmp_path, AV1)) == 1  # ...but another may still work
    [(_, marked)] = list(read_sidecars(tmp_path))
    assert marked.failed_encodes == ["hevc_amf cq34", "hevc_amf cq34"] and marked.encoded is None
    assert [p.name for p in tmp_path.iterdir()] == ["clip.json", "clip.mp4"]


@pytest.mark.skipif(not nvenc("av1_nvenc"), reason="no NVENC AV1 encoder here")
def test_auto_finds_this_machines_encoder() -> None:
    encode._AUTO.clear()
    found = resolve(ClipEncode(codec="auto"))
    assert found is not None and found.codec == "av1_nvenc"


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


@pytest.mark.skipif(not nvenc("av1_nvenc"), reason="no NVENC AV1 encoder here")
def test_the_keys_go_into_the_clip_when_it_is_encoded(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=640x360:r=30:d=2",
            "-f", "lavfi", "-i", "sine=d=2", "-c:v", h264(), "-c:a", "aac", "-shortest",
            str(clip),
        ],
        check=True,
    )  # fmt: skip
    make_clip(tmp_path, "clip.mp4", clip.read_bytes())
    [(sidecar_path, sidecar)] = list(read_sidecars(tmp_path))
    sidecar.inputs = [(0.0, "W", True), (1.0, "W", False)]
    sidecar.save(sidecar_path)
    result = encode_clip(clip, sidecar_path, sidecar, AV1, keys_position="middle-left")
    assert result.after > 0 and not result.kept  # replaced even if it did not shrink
    [(_, marked)] = list(read_sidecars(tmp_path))
    assert marked.keys_burned and marked.encoded == "av1_nvenc cq34"
    assert abs(probe(clip).duration_s - 2.0) < 0.15

    # The W key is lit (the app's amber) for the first second, not after.
    from finals_clipper.key_overlay import KeyOverlay, layout, overlay_height, placement

    pic = KeyOverlay(overlay_height(360))
    x0, y0 = placement((640, 360), pic.size, "middle-left")
    [w] = [b for b in layout()[0] if b.name == "W"]
    px = round(x0 + (w.x + w.w * 0.15) * pic.unit)
    py = round(y0 + (w.y + w.h * 0.15) * pic.unit)

    def pixel(at: float) -> tuple[int, ...]:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(clip), "-frames:v", "1",
             "-vf", f"crop=2:2:{px // 2 * 2}:{py // 2 * 2}", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=True,
        ).stdout  # fmt: skip
        return tuple(raw[:3])

    lit, dark = pixel(0.5), pixel(1.5)
    assert lit[0] > 180 and lit[1] > 120 and lit[2] < 110, lit  # amber
    assert max(dark) < 90, dark  # the key up again: grey on black
    # Burned in: no second overlay over it in the player.
    again = encode_clip(clip, sidecar_path, marked, AV1, keys_position="middle-left")
    assert again.after > 0


def test_a_clip_held_open_for_a_moment_is_still_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from finals_clipper import encode as encode_module

    part, clip = tmp_path / "a.encoding.mp4", tmp_path / "a.mp4"
    part.write_bytes(b"new")
    clip.write_bytes(b"old")
    real = Path.replace
    refusals = [2]

    def replace(self: Path, target: Path) -> Path:
        if refusals[0]:
            refusals[0] -= 1
            raise PermissionError(13, "Access is denied")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    encode_module._replace(part, clip, wait_s=0)
    assert clip.read_bytes() == b"new"
    refusals[0] = 9
    part.write_bytes(b"newer")
    with pytest.raises(PermissionError):
        encode_module._replace(part, clip, tries=3, wait_s=0)


def test_a_compact_clip_is_re_encoded_only_to_lay_its_keys_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(encode, "COMPACT_MBIT_S", 40.0)
    day = tmp_path / "2026-12-17"
    make_clip(day, "small.mp4")  # 1000 bytes in 5 s: compact, as the recording's clips are
    keyed = make_clip(day, "small-keys.mp4")
    sidecar = ClipSidecar.model_validate_json(keyed.with_suffix(".json").read_bytes())
    sidecar.inputs = [(0.5, "W", True)]
    sidecar.save(keyed.with_suffix(".json"))
    big = make_clip(day, "big.mp4")
    with big.open("r+b") as f:
        f.truncate(30_000_000)  # 48 Mbit/s: worth re-encoding

    def names(*, keys: bool = False) -> list[str]:
        return sorted(s.clip for _, s in pending_clips(tmp_path, AV1, keys=keys))

    assert names(keys=True) == ["big.mp4", "small-keys.mp4"]
    assert names() == ["big.mp4"]  # keys are not put on clips
    sidecar.keys_burned = True
    sidecar.save(keyed.with_suffix(".json"))
    assert names(keys=True) == ["big.mp4"]
