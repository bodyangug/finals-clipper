"""Smaller clips: re-encode cut clips once the game is closed.

A clip is cut without re-encoding, so it keeps OBS's bitrate: ~150 Mbit/s at 1440p60, about
250 MB for 15 s. Re-encoding it with the GPU's encoder (NVENC) at constant quality makes it
~6x smaller (AV1, cq 34: VMAF 94 against the cut clip) in ~6 s per clip. Decoding runs on
the CPU, so this waits until the game is closed and stops between clips when it starts.

The clip keeps its name and timeline; its sidecar records the encoding (`encoded`) and the
size it had, so a clip is never encoded twice. A clip that would not get smaller is kept as
it was, and marked all the same.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from finals_clipper.media import MediaError, Runner, find_tool, probe
from finals_clipper.process import read_sidecars

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    from finals_clipper.config import ClipEncode
    from finals_clipper.process import ClipSidecar

log = logging.getLogger(__name__)

# A clip may come out a frame or two shorter or longer; anything more means a broken encode.
DURATION_TOLERANCE_S = 0.5


def _run_low(
    args: Sequence[str], *, capture_output: bool = False, check: bool = False
) -> subprocess.CompletedProcess[bytes]:
    """ffmpeg below normal priority: whatever else runs comes first."""
    flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0
    return subprocess.run(args, capture_output=capture_output, check=check, creationflags=flags)


def encode_args(ffmpeg: str, src: Path, dest: Path, enc: ClipEncode, fps: float) -> list[str]:
    gop = max(1, round(fps * enc.keyframe_s))
    args = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?",
        "-c:v", enc.codec, "-preset", enc.preset, "-tune", "hq",
        "-rc", "vbr", "-cq", str(enc.cq), "-b:v", "0", "-g", str(gop),
    ]  # fmt: skip
    if enc.codec == "h264_nvenc":
        args += ["-profile:v", "high"]
    args += ["-c:a", "copy"]
    if dest.suffix.lower() == ".mp4":
        args += ["-movflags", "+faststart"]  # plays in the browser before it is all loaded
    return [*args, str(dest)]


@dataclass(frozen=True, slots=True)
class Encoded:
    clip: Path
    before: int
    after: int  # = before when the original was kept

    @property
    def kept(self) -> bool:
        return self.after >= self.before


def encode_clip(
    clip: Path,
    sidecar_path: Path,
    sidecar: ClipSidecar,
    enc: ClipEncode,
    *,
    ffmpeg: str | None = None,
    ffprobe: str | None = None,
    run: Runner = _run_low,
) -> Encoded:
    """Re-encode one clip in place and mark its sidecar. Raises `MediaError`."""
    before = clip.stat().st_size
    part = clip.with_name(f"{clip.stem}.encoding{clip.suffix}")
    part.unlink(missing_ok=True)
    source = probe(clip, ffprobe=ffprobe, run=run)
    exe = ffmpeg or find_tool("ffmpeg")
    result = run(encode_args(exe, clip, part, enc, source.fps), capture_output=True, check=False)
    if result.returncode != 0:
        part.unlink(missing_ok=True)
        tail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        raise MediaError(f"could not encode {clip.name}: {' '.join(tail) or 'ffmpeg failed'}")
    try:
        length = probe(part, ffprobe=ffprobe, run=run).duration_s
        if abs(length - source.duration_s) > DURATION_TOLERANCE_S:
            raise MediaError(
                f"{clip.name}: encoded {length:.1f} s long, the clip is {source.duration_s:.1f} s"
            )
        after = part.stat().st_size
        if after < before:
            part.replace(clip)  # refused while a player holds the clip: tried again next time
        else:
            after = before
    except OSError as exc:
        raise MediaError(f"could not replace {clip.name}: {exc}") from exc
    finally:
        part.unlink(missing_ok=True)
    sidecar.encoded = enc.label
    sidecar.original_bytes = before
    sidecar.save(sidecar_path)
    return Encoded(clip, before, after)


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


def pending_clips(output_dir: Path) -> list[tuple[Path, ClipSidecar]]:
    """Sidecars of clips not re-encoded yet whose clip is there, oldest folder first."""
    return [
        (path, sidecar)
        for path, sidecar in read_sidecars(output_dir)
        if sidecar.encoded is None and (path.parent / sidecar.clip).is_file()
    ]


_ONE_PASS = threading.Lock()  # one pass at a time in this process...
LOCK_FILE = ".encoding.lock"  # ...and across processes (the app and `compress`), per folder


@contextlib.contextmanager
def _folder_lock(folder: Path) -> Iterator[bool]:
    """True if no other process encodes this folder; the OS lets go if the process dies."""
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / LOCK_FILE, os.O_RDWR | os.O_CREAT)
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True
    finally:
        os.close(fd)


def encode_pending(
    output_dir: Path,
    enc: ClipEncode,
    *,
    stop: Callable[[], bool] = lambda: False,
    progress: Callable[[int, int], None] | None = None,
    encode: Callable[[Path, Path, ClipSidecar, ClipEncode], Encoded] = encode_clip,
) -> EncodePass | None:
    """Re-encode every clip not re-encoded yet; None if another pass is running."""
    done = EncodePass()
    if enc.codec == "copy":
        return done
    if not _ONE_PASS.acquire(blocking=False):
        return None
    try:
        with _folder_lock(output_dir) as mine:
            return _encode_all(output_dir, enc, stop, progress, encode) if mine else None
    finally:
        _ONE_PASS.release()


def _encode_all(
    output_dir: Path,
    enc: ClipEncode,
    stop: Callable[[], bool],
    progress: Callable[[int, int], None] | None,
    encode: Callable[[Path, Path, ClipSidecar, ClipEncode], Encoded],
) -> EncodePass:
    done = EncodePass()
    todo = pending_clips(output_dir)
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
            "clips encoded with %s: %d, kept as cut: %d, failed: %d; %.1f GB freed",
            enc.label, done.encoded, done.kept, done.failed, done.saved_bytes / 1024**3,
        )  # fmt: skip
    return done
