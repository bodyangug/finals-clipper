"""Thin wrappers around ffmpeg / ffprobe: probing and cutting without re-encoding.

All commands are built as argument lists (never through a shell), so paths with spaces or
quotes are safe.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import numpy as np
from numpy.typing import NDArray

if TYPE_CHECKING:
    from collections.abc import Sequence

GrayFrame = NDArray[np.uint8]


class MediaError(Exception):
    """ffmpeg/ffprobe is missing, failed, or the file is not a usable video."""


class Runner(Protocol):
    def __call__(
        self, args: Sequence[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]: ...


# ffmpeg and ffprobe are console programs: started from an app without a console (the tray
# app runs on pythonw) each would open a console window of its own, over the game.
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


# ffmpeg/ffprobe that runs longer than this hangs (a network drive, a GPU driver): it is
# stopped and fails, so one stuck run does not hold up every clip after it.
TOOL_TIMEOUT_S = 1800.0


# Below the game: a run started during a match yields the CPU and the disk to it.
BELOW_NORMAL = subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0


def run_tool(
    args: Sequence[str],
    *,
    capture_output: bool = True,
    check: bool = False,
    timeout_s: float = TOOL_TIMEOUT_S,
    creationflags: int = NO_WINDOW,
    gentle: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """subprocess.run for ffmpeg/ffprobe: no console window, and a run past `timeout_s` is
    killed and fails like any failed run (CalledProcessError with `check`).

    `gentle`: below normal CPU priority and low disk priority, for work during a match.
    """
    if gentle:
        return _run_gentle(args, capture_output, check, timeout_s, creationflags | BELOW_NORMAL)
    try:
        return subprocess.run(
            args, capture_output=capture_output, check=check, timeout=timeout_s,
            creationflags=creationflags,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        message = f"{Path(args[0]).name} timed out after {timeout_s:.0f} s".encode()
        if check:
            raise subprocess.CalledProcessError(-1, list(args), b"", message) from None
        return subprocess.CompletedProcess(list(args), -1, b"", message)


def _run_gentle(
    args: Sequence[str], capture_output: bool, check: bool, timeout_s: float, flags: int
) -> subprocess.CompletedProcess[bytes]:
    pipe = subprocess.PIPE if capture_output else None
    proc = subprocess.Popen(args, stdout=pipe, stderr=pipe, creationflags=flags)
    try:
        import psutil

        psutil.Process(proc.pid).ionice(psutil.IOPRIO_LOW)
    except Exception:  # gone already, or no I/O priorities here: the CPU's is set
        pass
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        out, err = b"", f"{Path(args[0]).name} timed out after {timeout_s:.0f} s".encode()
        code = -1
    else:
        code = proc.returncode
    if check and code != 0:
        raise subprocess.CalledProcessError(code, list(args), out, err)
    return subprocess.CompletedProcess(list(args), code, out or b"", err or b"")


def _run(
    args: Sequence[str], *, capture_output: bool, check: bool
) -> subprocess.CompletedProcess[bytes]:
    return run_tool(args, capture_output=capture_output, check=check)


def run_gentle(
    args: Sequence[str], *, capture_output: bool, check: bool
) -> subprocess.CompletedProcess[bytes]:
    """A `Runner` for work during a match: below the game for the CPU and the disk."""
    return run_tool(args, capture_output=capture_output, check=check, gentle=True)


def find_tool(name: str) -> str:
    """ffmpeg/ffprobe: the exe's own copy (ffmpeg\\ next to it), else PATH, else the user's.

    The exe prefers the copy it was built and tested with to whatever PATH has.
    """
    from finals_clipper.paths import app_home, frozen

    exe = f"{name}.exe" if sys.platform == "win32" else name
    if frozen():
        here = Path(sys.executable).parent
        for folder in (here / "ffmpeg", here):
            if (folder / exe).is_file():
                return str(folder / exe)
    path = shutil.which(name)
    if path is not None:
        return path
    for folder in (app_home() / "ffmpeg", app_home() / "ffmpeg" / "bin"):
        if (folder / exe).is_file():
            return str(folder / exe)
    raise MediaError(f"{name} not found on PATH or next to the app")


@dataclass(frozen=True, slots=True)
class VideoInfo:
    width: int
    height: int
    duration_s: float
    fps: float
    codec: str


@dataclass(frozen=True, slots=True)
class PixelRegion:
    """`(left, top, right, bottom)` in pixels, right/bottom exclusive."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def __post_init__(self) -> None:
        if self.left < 0 or self.top < 0 or self.width <= 0 or self.height <= 0:
            raise ValueError(f"invalid pixel region {self}")


def probe(path: Path, *, ffprobe: str | None = None, run: Runner = _run) -> VideoInfo:
    """Size, length, frame rate and codec of the first video stream."""
    exe = ffprobe or find_tool("ffprobe")
    args = [
        exe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate,codec_name:format=duration",
        "-of", "json", str(path),
    ]  # fmt: skip
    result = run(args, capture_output=True, check=False)
    if result.returncode != 0:
        raise MediaError(f"ffprobe failed for {path}: {_stderr(result)}")
    try:
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        rate = Fraction(stream["avg_frame_rate"])
        width, height = int(stream["width"]), int(stream["height"])
        fps = float(rate) if rate > 0 else 0.0
        codec = str(stream["codec_name"])
        duration = float(data["format"]["duration"])
    except (KeyError, IndexError, ValueError, ZeroDivisionError) as exc:
        raise MediaError(f"{path} has no readable video stream") from exc
    return VideoInfo(width, height, duration, fps, codec)


def copy_cut_args(
    ffmpeg: str, src: Path, dest: Path, start_s: float, end_s: float, *, faststart: bool = True
) -> list[str]:
    """Lossless cut (stream copy). Starts at the keyframe at or before `start_s`.

    `faststart` moves the index to the front (it plays before it is all loaded) by writing
    the file a second time; a clip to be re-encoded gets it then.
    """
    _check_span(start_s, end_s)
    return [
        ffmpeg, "-v", "error", "-nostdin", "-n",
        "-ss", f"{start_s:.3f}", "-i", str(src), "-t", f"{end_s - start_s:.3f}",
        "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-avoid_negative_ts", "make_zero",
        *(["-movflags", "+faststart"] if faststart else []), str(dest),
    ]  # fmt: skip


def cut_copy(
    src: Path,
    dest: Path,
    start_s: float,
    end_s: float,
    *,
    ffmpeg: str | None = None,
    ffprobe: str | None = None,
    run: Runner = _run,
    faststart: bool = True,
) -> float:
    """Cut `[start_s, end_s]` without re-encoding. Returns where the clip really starts.

    A stream copy can only start on a keyframe, so the clip begins at the last keyframe at
    or before `start_s` (and still ends at `end_s`). Event times inside the clip are
    counted from there.
    """
    exe = ffmpeg or find_tool("ffmpeg")
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = copy_cut_args(exe, src, dest, start_s, end_s, faststart=faststart)
    result = run(args, capture_output=True, check=False)
    if result.returncode != 0:
        dest.unlink(missing_ok=True)
        raise MediaError(f"could not cut {dest.name}: {_stderr(result)}")
    key = keyframe_before(src, start_s, ffprobe=ffprobe, run=run)
    if key is None:  # no index to read: the clip's length gives it to within a frame or two
        key = end_s - probe(dest, ffprobe=ffprobe, run=run).duration_s
    return min(start_s, max(0.0, key))


def keyframe_before(
    path: Path,
    t: float,
    *,
    ffprobe: str | None = None,
    run: Runner = _run,
    lookback_s: Sequence[float] = (10.0, 60.0),
) -> float | None:
    """Time of the last video keyframe at or before `t` (from the start of the file)."""
    exe = ffprobe or find_tool("ffprobe")
    for back in lookback_s:
        lo = max(0.0, t - back)
        args = [
            exe, "-v", "error", "-select_streams", "v:0",
            "-read_intervals", f"{lo:.3f}%{t + 0.001:.3f}",
            "-show_entries", "packet=pts_time,flags:format=start_time",
            "-of", "json", str(path),
        ]  # fmt: skip
        result = run(args, capture_output=True, check=False)
        if result.returncode != 0:
            return None
        try:
            data = json.loads(result.stdout)
            base = float(data.get("format", {}).get("start_time") or 0.0)
            keys = [
                float(p["pts_time"]) - base
                for p in data.get("packets", [])
                if "K" in p.get("flags", "") and p.get("pts_time") not in (None, "N/A")
            ]
        except (ValueError, TypeError):
            return None
        before = [k for k in keys if k <= t + 1e-3]
        if before:
            return max(before)
        if lo == 0.0:
            break
    return None


def _check_span(start_s: float, end_s: float) -> None:
    if start_s < 0 or end_s <= start_s:
        raise ValueError(f"bad time span {start_s:.3f}..{end_s:.3f}")


def _stderr(result: subprocess.CompletedProcess[bytes]) -> str:
    text = (result.stderr or b"").decode("utf-8", "replace").strip()
    return text.splitlines()[-1] if text else f"exit code {result.returncode}"
