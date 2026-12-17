"""Smaller clips: re-encode cut clips between matches and once the game is closed.

A clip is cut without re-encoding, so it keeps OBS's bitrate: ~150 Mbit/s at 1440p60, about
250 MB for 15 s. Re-encoding it with the GPU's encoder (NVENC) at constant quality makes it
~6x smaller (AV1, cq 34: VMAF 94 against the cut clip) in ~6 s per clip. Decoding runs on
the CPU, so this waits for the game's menus or its exit and stops between clips when a
match starts ([clip.encode] between_matches).

The clip keeps its name and timeline; its sidecar records the encoding (`encoded`) and the
size it had, so a clip is never encoded twice. A clip with the keys held during it ([clip]
keys, live mode) gets the key overlay laid on in the same encode ([clip] keys_on_clip), so
the file itself shows them; its sidecar notes `keys_burned`. A clip that would not get
smaller is kept as it was, and marked all the same. The built-in recording's clips are
compact as cut (`COMPACT_MBIT_S`): they are re-encoded only to lay their keys on, after the
game's exit, not between matches. A clip ffmpeg fails on is tried again
on the next pass, and left as cut after `MAX_FAILURES` failures with the same encoding.

`codec = "auto"` takes the first encoder this machine's GPU and ffmpeg can run (NVIDIA, then
AMD, then Intel; AV1, then HEVC, then H.264), found with a few frames' test encode. `cq` is on
AV1's scale; the others get a lower value for the same picture (`QUALITY_OFFSET`, measured
with VMAF on a 1440p60 game recording: AV1 cq 34 = 97, 35 MB per 10 s; HEVC NVENC cq 26 = 97,
49 MB; H.264 NVENC cq 26 = 97, 55 MB; HEVC QSV 26 = 97, 37 MB; H.264 QSV 28 = 97, 43 MB).
"""

from __future__ import annotations

import functools
import logging
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from finals_clipper.filelock import FileLock
from finals_clipper.media import NO_WINDOW, MediaError, Runner, find_tool, probe, run_tool
from finals_clipper.process import read_sidecars

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from finals_clipper.config import ClipEncode
    from finals_clipper.media import VideoInfo
    from finals_clipper.process import ClipSidecar

log = logging.getLogger(__name__)

# A clip may come out a frame or two shorter or longer; anything more means a broken encode.
DURATION_TOLERANCE_S = 0.5
MAX_FAILURES = 2  # failed encodes with one encoding before a clip is left as cut

# "auto": the order encoders are tried in. AV1 on AMD and Intel is left out until checked.
AUTO_ORDER = (
    "av1_nvenc", "hevc_nvenc", "hevc_amf", "hevc_qsv", "h264_nvenc", "h264_amf", "h264_qsv",
)  # fmt: skip
# Subtracted from `cq` (AV1's scale) for the same picture quality.
QUALITY_OFFSET = {
    "av1_nvenc": 0, "hevc_nvenc": 8, "h264_nvenc": 8,
    "hevc_qsv": 8, "h264_qsv": 6, "hevc_amf": 8, "h264_amf": 8,
}  # fmt: skip


def _run_low(
    args: Sequence[str], *, capture_output: bool = False, check: bool = False
) -> subprocess.CompletedProcess[bytes]:
    """ffmpeg below normal priority: whatever else runs comes first."""
    return run_tool(args, capture_output=capture_output, check=check, gentle=True)


def quality(enc: ClipEncode) -> int:
    """The encoder's own quality value for `enc.cq` (given on AV1's scale)."""
    return max(1, enc.cq - QUALITY_OFFSET.get(enc.codec, 0))


def video_args(enc: ClipEncode, gop: int) -> list[str]:
    """`-c:v` and the encoder's options: constant quality, a keyframe every `gop` frames."""
    codec, q = enc.codec, str(quality(enc))
    args = ["-c:v", codec]
    if codec.endswith("_nvenc"):
        args += ["-preset", enc.preset, "-tune", "hq", "-rc", "vbr", "-cq", q, "-b:v", "0"]
        if codec != "av1_nvenc":  # their default cap holds HEVC at ~22 Mbit/s whatever cq says
            args += ["-maxrate", "300M", "-bufsize", "600M"]
    elif codec.endswith("_qsv"):
        args += ["-preset", "slower", "-global_quality", q]
    elif codec.endswith("_amf"):
        args += ["-quality", "quality", "-rc", "cqp", "-qp_i", q, "-qp_p", q, "-qp_b", q]
    if codec.startswith("h264_"):
        args += ["-profile:v", "high"]
    return [*args, "-g", str(gop)]


def encode_args(
    ffmpeg: str,
    src: Path,
    dest: Path,
    enc: ClipEncode,
    fps: float,
    overlay: tuple[tuple[int, int], tuple[int, int]] | None = None,
) -> list[str]:
    """ffmpeg's arguments; with `overlay` ((width, height), (x, y)) raw RGBA frames of the
    key overlay come on stdin at `fps` and are laid over the video."""
    gop = max(1, round(fps * enc.keyframe_s))
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
    if overlay is None:
        args += ["-map", "0:v:0"]
    else:
        (w, h), (x, y) = overlay
        args += [
            "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w}x{h}", "-r", f"{fps:g}",
            "-i", "pipe:0",
            "-filter_complex", f"[0:v:0][1:v]overlay={x}:{y}:eof_action=pass[v]",
            "-map", "[v]",
        ]  # fmt: skip
    args += ["-map", "0:a?", *video_args(enc, gop)]
    args += ["-c:a", "copy"]
    if dest.suffix.lower() == ".mp4":
        args += ["-movflags", "+faststart"]  # plays in the browser before it is all loaded
    return [*args, str(dest)]


@dataclass(frozen=True, slots=True)
class Encoded:
    clip: Path
    before: int
    after: int  # = before when the original was kept
    keys: bool = False  # the key overlay was laid on: replaced whatever its size

    @property
    def kept(self) -> bool:
        return not self.keys and self.after >= self.before


def encode_clip(
    clip: Path,
    sidecar_path: Path,
    sidecar: ClipSidecar,
    enc: ClipEncode,
    *,
    ffmpeg: str | None = None,
    ffprobe: str | None = None,
    run: Runner = _run_low,
    keys_position: str | None = None,
) -> Encoded:
    """Re-encode one clip in place and mark its sidecar. Raises `MediaError`.

    With `keys_position`, a clip with its keys gets the key overlay laid on there.
    """
    before = clip.stat().st_size
    part = clip.with_name(f"{clip.stem}.encoding{clip.suffix}")
    part.unlink(missing_ok=True)
    source = probe(clip, ffprobe=ffprobe, run=run)
    exe = ffmpeg or find_tool("ffmpeg")
    keys = sidecar.inputs if keys_position and not sidecar.keys_burned else None
    if keys:
        result = _encode_with_keys(exe, clip, part, enc, source, keys, keys_position or "")
    else:
        args = encode_args(exe, clip, part, enc, source.fps)
        result = run(args, capture_output=True, check=False)
    if result.returncode != 0:
        part.unlink(missing_ok=True)
        _failed(sidecar, sidecar_path, enc)
        tail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        raise MediaError(f"could not encode {clip.name}: {' '.join(tail) or 'ffmpeg failed'}")
    try:
        length = probe(part, ffprobe=ffprobe, run=run).duration_s
        if abs(length - source.duration_s) > DURATION_TOLERANCE_S:
            _failed(sidecar, sidecar_path, enc)
            raise MediaError(
                f"{clip.name}: encoded {length:.1f} s long, the clip is {source.duration_s:.1f} s"
            )
        after = part.stat().st_size
        if after < before or keys:  # with the keys on it, it is the clip now, whatever its size
            _replace(part, clip)
        else:
            after = before
    except OSError as exc:
        raise MediaError(f"could not replace {clip.name}: {exc}") from exc
    finally:
        part.unlink(missing_ok=True)
    sidecar.encoded = enc.label
    sidecar.original_bytes = before
    if keys:
        sidecar.keys_burned = True
    sidecar.save(sidecar_path)
    return Encoded(clip, before, after, keys=bool(keys))


def _encode_with_keys(
    ffmpeg: str,
    clip: Path,
    part: Path,
    enc: ClipEncode,
    source: VideoInfo,
    keys: Sequence[tuple[float, str, bool]],
    position: str,
) -> subprocess.CompletedProcess[bytes]:
    """The encode with the key overlay's frames fed to ffmpeg, below normal priority."""
    from finals_clipper.key_overlay import KeyOverlay, frames, overlay_height, placement
    from finals_clipper.share import run_fed

    pic = KeyOverlay(overlay_height(source.height))
    spot = placement((source.width, source.height), pic.size, position)
    args = encode_args(ffmpeg, clip, part, enc, source.fps, (pic.size, spot))
    flags = (subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0) | NO_WINDOW
    try:
        return run_fed(args, frames(keys, source.duration_s, source.fps, pic), creationflags=flags)
    except OSError as exc:  # no ffmpeg
        return subprocess.CompletedProcess(args, -1, b"", str(exc).encode())


def _replace(part: Path, clip: Path, *, tries: int = 5, wait_s: float = 1.0) -> None:
    """`part` becomes `clip`. Windows refuses while something has the clip open (a player, a
    preview, a virus scan): asked again a few times, then left for the next pass."""
    for left in range(tries - 1, -1, -1):
        try:
            part.replace(clip)
            return
        except PermissionError:
            if not left:
                raise
            time.sleep(wait_s)


def _failed(sidecar: ClipSidecar, sidecar_path: Path, enc: ClipEncode) -> None:
    """Count a failed encode: after MAX_FAILURES with this encoding the clip stays as cut."""
    sidecar.failed_encodes.append(enc.label)
    try:
        sidecar.save(sidecar_path)
    except OSError as exc:
        log.warning("could not mark %s: %s", sidecar_path.name, exc)


def gave_up(sidecar: ClipSidecar, enc: ClipEncode) -> bool:
    return sidecar.failed_encodes.count(enc.label) >= MAX_FAILURES


def _run_test(args: Sequence[str]) -> bool:
    try:  # five frames: a GPU that needs longer is not one to encode with
        done = run_tool(args, timeout_s=60.0)
    except OSError:
        return False
    return done.returncode == 0


def works(
    ffmpeg: str, enc: ClipEncode, *, run: Callable[[Sequence[str]], bool] | None = None
) -> bool:
    """This machine's GPU and ffmpeg can encode with `enc`: a few frames' test encode."""
    args = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=black:s=1280x720:r=30", "-frames:v", "5",
        *video_args(enc, 30), "-f", "null", "-",
    ]  # fmt: skip
    return (run or _run_test)(args)


_AUTO: dict[tuple[str, int, str, float], str] = {}  # what worked, per ffmpeg and settings


def _auto(ffmpeg: str, cq: int, preset: str, keyframe_s: float) -> str | None:
    """The first encoder that works. Only a found one is remembered: a GPU busy or asleep
    at the first try gets another chance on the next pass."""
    from finals_clipper.config import ClipEncode

    key = (ffmpeg, cq, preset, keyframe_s)
    if key in _AUTO:
        return _AUTO[key]
    for codec in AUTO_ORDER:
        if works(ffmpeg, ClipEncode(codec=codec, cq=cq, preset=preset, keyframe_s=keyframe_s)):  # type: ignore[arg-type]
            _AUTO[key] = codec
            return codec
    return None


def resolve(enc: ClipEncode, *, ffmpeg: str | None = None) -> ClipEncode | None:
    """`enc` with "auto" replaced by this machine's encoder; None: none works (keep as cut)."""
    if enc.codec != "auto":
        return enc
    exe = ffmpeg or find_tool("ffmpeg")
    codec = _auto(exe, enc.cq, enc.preset, enc.keyframe_s)
    return enc.model_copy(update={"codec": codec}) if codec else None


@dataclass(slots=True)
class EncodePass:
    encoded: int = 0
    kept: int = 0  # would not have got smaller
    failed: int = 0
    before: int = 0
    after: int = 0
    stopped: bool = False  # the game started: the rest waits for the next pass

    @property
    def saved_bytes(self) -> int:
        return self.before - self.after

    def add(self, other: EncodePass) -> None:
        self.encoded += other.encoded
        self.kept += other.kept
        self.failed += other.failed
        self.before += other.before
        self.after += other.after


# A clip at no more than this bitrate as cut is compact already: the built-in recording's
# HEVC is ~16 Mbit/s, and AV1 at cq 34 comes out about the same (71 clips of an evening:
# 3627 MB as cut, 3612 MB encoded). OBS's buffer is ~150 Mbit/s.
COMPACT_MBIT_S = 40.0


def compact(clip: Path, sidecar: ClipSidecar) -> bool:
    """Re-encoding this clip would save next to nothing."""
    length = sidecar.source_end_s - sidecar.source_start_s
    return length > 0 and clip.stat().st_size * 8 / length / 1e6 <= COMPACT_MBIT_S


def pending_clips(
    output_dir: Path,
    enc: ClipEncode | None = None,
    *,
    skip_compact: bool = False,
    keys: bool = False,
) -> list[tuple[Path, ClipSidecar]]:
    """Sidecars of clips not re-encoded yet whose clip is there, oldest folder first.

    With `enc`, not the clips that failed with it MAX_FAILURES times already. With
    `skip_compact`, a `compact` clip only to lay its keys on (`keys`: they go on clips).
    """
    found = []
    for path, sidecar in read_sidecars(output_dir):
        clip = path.parent / sidecar.clip
        if sidecar.encoded is not None or (enc is not None and gave_up(sidecar, enc)):
            continue
        if not clip.is_file():
            continue
        to_key = keys and bool(sidecar.inputs) and not sidecar.keys_burned
        if skip_compact and not to_key and compact(clip, sidecar):
            continue  # as cut it stays: small already, and no keys to put on it
        found.append((path, sidecar))
    return found


_ONE_PASS = threading.Lock()  # one pass at a time in this process...
LOCK_FILE = ".encoding.lock"  # ...and across processes (the app and `compress`), per folder


def folder_lock(folder: Path) -> FileLock:
    return FileLock(folder / LOCK_FILE)


def encode_pending(
    output_dir: Path,
    enc: ClipEncode,
    *,
    stop: Callable[[], bool] = lambda: False,
    progress: Callable[[int, int], None] | None = None,
    encode: Callable[[Path, Path, ClipSidecar, ClipEncode], Encoded] = encode_clip,
    keys_position: str | None = None,
    skip_compact: bool = False,
) -> EncodePass | None:
    """Re-encode every clip not re-encoded yet; None if another pass is running.

    With `keys_position`, the key overlay goes on the clips that have their keys. With
    `skip_compact` (the built-in recording), a compact clip is re-encoded only for that."""
    if keys_position is not None and encode is encode_clip:
        encode = functools.partial(encode_clip, keys_position=keys_position)
    done = EncodePass()
    if enc.codec == "copy":
        return done
    try:
        found = resolve(enc)
    except MediaError as exc:  # no ffmpeg
        log.warning("clips not encoded: %s", exc)
        return done
    if found is None:
        log.warning("no GPU encoder this ffmpeg can use: clips stay as cut")
        return done
    enc = found
    if not _ONE_PASS.acquire(blocking=False):
        return None
    try:
        with folder_lock(output_dir) as mine:
            if not mine:
                return None
            todo = pending_clips(
                output_dir, enc, skip_compact=skip_compact, keys=keys_position is not None
            )
            return _encode_all(todo, enc, stop, progress, encode)
    finally:
        _ONE_PASS.release()


def _encode_all(
    todo: list[tuple[Path, ClipSidecar]],
    enc: ClipEncode,
    stop: Callable[[], bool],
    progress: Callable[[int, int], None] | None,
    encode: Callable[[Path, Path, ClipSidecar, ClipEncode], Encoded],
) -> EncodePass:
    done = EncodePass()
    for i, (sidecar_path, sidecar) in enumerate(todo):
        if stop():
            done.stopped = True
            log.info("clip encoding stopped: the game started; %d left", len(todo) - i)
            break
        if progress is not None:
            progress(i, len(todo))
        clip = sidecar_path.parent / sidecar.clip
        try:
            result = encode(clip, sidecar_path, sidecar, enc)
        except (MediaError, OSError) as exc:
            done.failed += 1
            log.warning("clip not encoded: %s", exc)
            continue
        done.before += result.before
        done.after += result.after
        if result.kept:
            done.kept += 1
        else:
            done.encoded += 1
    if todo:
        log.info(
            "clips encoded with %s: %d, kept as cut: %d, failed: %d; %.2f GB freed",
            enc.label, done.encoded, done.kept, done.failed, max(0, done.saved_bytes) / 1024**3,
        )  # fmt: skip
    return done
