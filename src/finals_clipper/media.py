"""Thin wrappers around ffmpeg / ffprobe: probing, reading ROI frames, cutting segments.

ffmpeg does the heavy lifting (decoding, cropping, colour conversion, cutting), so Python
only ever sees the small ROI in grayscale. All commands are built as argument lists
(never through a shell), so paths with spaces or quotes are safe.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import numpy as np
from numpy.typing import NDArray

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

GrayFrame = NDArray[np.uint8]
BgrImage = NDArray[np.uint8]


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
# stopped and fails, so one stuck run does not hold up every recording and clip after it.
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
    # No duration in the header: the recording was cut off mid-write (OBS killed). Players
    # cannot seek in such a file until it is remuxed.
    cut_off: bool = False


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

    def even(self) -> PixelRegion:
        """The smallest region with even edges that contains this one.

        ffmpeg's crop filter silently rounds sizes (and, depending on how the decoder was
        set up, offsets) down to the chroma grid of 4:2:0 video. A crop that is already on
        that grid comes out exactly as asked.
        """
        return PixelRegion(
            self.left & ~1, self.top & ~1, (self.right + 1) & ~1, (self.bottom + 1) & ~1
        )


def probe(
    path: Path, *, ffprobe: str | None = None, run: Runner = _run, measure_cut_off: bool = True
) -> VideoInfo:
    """Size, length, frame rate and codec of the first video stream.

    A cut-off recording has no length in its header; with `measure_cut_off` it is read
    from the last frame (~10 s per 10 GB), otherwise it is reported as 0.
    """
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
    except (KeyError, IndexError, ValueError, ZeroDivisionError) as exc:
        raise MediaError(f"{path} has no readable video stream") from exc
    duration = data.get("format", {}).get("duration")
    if duration not in (None, "N/A"):
        return VideoInfo(width, height, float(duration), fps, codec)
    # A recording cut off mid-write (OBS killed or crashed) has no duration in its header;
    # mkv keeps everything up to that moment readable.
    measured = last_frame_time(path, ffprobe=exe, run=run) if measure_cut_off else 0.0
    return VideoInfo(width, height, measured, fps, codec, cut_off=True)


def last_frame_time(path: Path, *, ffprobe: str | None = None, run: Runner = _run) -> float:
    """Time of the last video packet, read packet by packet (no decoding: ~10 s per 10 GB)."""
    exe = ffprobe or find_tool("ffprobe")
    args = [
        exe, "-v", "quiet", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path),
    ]  # fmt: skip
    result = run(args, capture_output=True, check=False)
    times = []
    for line in result.stdout.decode("ascii", "replace").split():
        with contextlib.suppress(ValueError):
            times.append(float(line.strip(",")))
    if not times:
        raise MediaError(f"{path} has no readable video frames: {_stderr(result)}")
    return max(times)


# NVIDIA's own decoders by codec. `-hwaccel cuda` refuses OBS's 1440p H.264 recordings
# (cuvidCreateDecoder: invalid argument) and ffmpeg then quietly decodes on the CPU;
# h264_cuvid decodes them, and crops on the GPU, so only the ROI is copied back.
CUVID_DECODERS = {
    "h264": "h264_cuvid",
    "hevc": "hevc_cuvid",
    "av1": "av1_cuvid",
    "vp9": "vp9_cuvid",
}
_gpu_checked: dict[tuple[str, str], bool] = {}


def gpu_decoder(
    path: Path, info: VideoInfo | None, *, ffmpeg: str, run: Runner = _run
) -> str | None:
    """The NVIDIA decoder for this recording, if one decodes its first frame."""
    decoder = CUVID_DECODERS.get(info.codec) if info is not None else None
    if decoder is None:
        return None
    key = (ffmpeg, str(path))
    if key not in _gpu_checked:
        args = [ffmpeg, "-v", "error", "-nostdin", "-c:v", decoder, "-i", str(path)]
        args += ["-an", "-frames:v", "1", "-f", "null", "-"]
        try:
            _gpu_checked[key] = run(args, capture_output=True, check=False).returncode == 0
        except OSError:
            _gpu_checked[key] = False
    return decoder if _gpu_checked[key] else None


def read_roi_frames(
    path: Path,
    region: PixelRegion,
    *,
    fps: float = 30.0,
    hwaccel: str | None = None,
    info: VideoInfo | None = None,
    ffmpeg: str | None = None,
    run: Runner = _run,
) -> Iterator[tuple[float, GrayFrame]]:
    """Yield `(seconds, gray ROI frame)` at a constant `fps`.

    ffmpeg decodes, crops to the region, resamples to `fps` and converts to 8-bit gray, so
    only `width * height` bytes per frame cross the pipe. With `hwaccel="cuda"` and the
    video's `info`, NVIDIA's decoder for the codec decodes and crops on the GPU when it can
    (else `-hwaccel cuda` is passed as given). Closing the generator early stops ffmpeg.
    """
    if fps <= 0:
        raise ValueError("fps must be positive")
    exe = ffmpeg or find_tool("ffmpeg")
    # Crop on the chroma grid and cut the requested region out in numpy: an odd crop gets
    # rounded by ffmpeg, and a frame size that differs from what we read shears every frame.
    outer = region.even()
    dx, dy = region.left - outer.left, region.top - outer.top
    crop = f"crop={outer.width}:{outer.height}:{outer.left}:{outer.top}:exact=1,"
    args = [exe, "-v", "error", "-nostdin"]
    fits = info is not None and outer.right <= info.width and outer.bottom <= info.height
    decoder = gpu_decoder(path, info, ffmpeg=exe, run=run) if hwaccel == "cuda" and fits else None
    if decoder is not None and info is not None:
        below, right = info.height - outer.bottom, info.width - outer.right
        args += ["-c:v", decoder, "-crop", f"{outer.top}x{below}x{outer.left}x{right}"]
        crop = ""
    elif hwaccel and hwaccel != "cuda":
        # "cuda" with no NVIDIA decoder for this file (another GPU, no GPU): the CPU decodes;
        # passing -hwaccel cuda there would fail where no CUDA device exists.
        args += ["-hwaccel", hwaccel]
    args += [
        "-i", str(path), "-an", "-sn", "-dn",
        "-vf", f"{crop}fps={fps},format=gray",
        "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
    ]  # fmt: skip

    frame_bytes = outer.width * outer.height
    # stderr goes to a temp file, not a pipe: a damaged recording can make ffmpeg print an
    # error per frame, and a full stderr pipe would block it while we wait on stdout.
    with tempfile.TemporaryFile() as err_file:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=err_file, creationflags=NO_WINDOW
        )
        assert proc.stdout is not None
        finished = False
        leftover = 0
        try:
            index = 0
            while True:
                chunk = proc.stdout.read(frame_bytes)
                if len(chunk) < frame_bytes:
                    leftover = len(chunk)
                    break
                full = np.frombuffer(chunk, dtype=np.uint8).reshape(outer.height, outer.width)
                yield index / fps, full[dy : dy + region.height, dx : dx + region.width]
                index += 1
            finished = True
        finally:
            if not finished:
                proc.kill()
            proc.stdout.close()
            code = proc.wait()
        if code != 0:
            err_file.seek(0)
            lines = err_file.read().decode("utf-8", "replace").strip().splitlines()
            detail = lines[-1] if lines else f"exit code {code}"
            raise MediaError(f"ffmpeg failed reading {path}: {detail}")
        if leftover:
            raise MediaError(
                f"ffmpeg output for {path} does not split into {outer.width}x{outer.height} "
                f"frames ({leftover} bytes left over): frame size mismatch"
            )


def extract_frame(
    path: Path, at_s: float, *, ffmpeg: str | None = None, run: Runner = _run
) -> BgrImage:
    """Decode one full-resolution frame at `at_s` seconds as a BGR image."""
    import cv2  # local import: only calibration needs it here

    exe = ffmpeg or find_tool("ffmpeg")
    args = [
        exe, "-v", "error", "-nostdin", "-ss", f"{at_s:.3f}", "-i", str(path),
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1",
    ]  # fmt: skip
    result = run(args, capture_output=True, check=False)
    if result.returncode != 0 or not result.stdout:
        raise MediaError(f"could not read a frame at {at_s:.1f} s from {path}: {_stderr(result)}")
    image = cv2.imdecode(np.frombuffer(result.stdout, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise MediaError(f"ffmpeg returned an unreadable frame from {path}")
    return np.asarray(image, dtype=np.uint8)


def read_region_at(
    path: Path,
    at_s: float,
    region: PixelRegion,
    *,
    ffmpeg: str | None = None,
    run: Runner = _run,
) -> BgrImage:
    """One frame at `at_s` seconds, cropped to `region`, as BGR.

    Cheaper than `extract_frame` when only a small part is needed: no PNG round trip.
    """
    exe = ffmpeg or find_tool("ffmpeg")
    outer = region.even()
    dx, dy = region.left - outer.left, region.top - outer.top
    args = [
        exe, "-v", "error", "-nostdin", "-ss", f"{max(0.0, at_s):.3f}", "-i", str(path),
        "-an", "-sn", "-dn", "-frames:v", "1",
        "-vf", f"crop={outer.width}:{outer.height}:{outer.left}:{outer.top}:exact=1",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
    ]  # fmt: skip
    result = run(args, capture_output=True, check=False)
    size = outer.width * outer.height * 3
    if result.returncode != 0 or len(result.stdout) < size:
        raise MediaError(f"could not read a frame at {at_s:.1f} s from {path}: {_stderr(result)}")
    full = np.frombuffer(result.stdout[:size], dtype=np.uint8).reshape(outer.height, outer.width, 3)
    return np.ascontiguousarray(full[dy : dy + region.height, dx : dx + region.width])


def render_thumbnail(
    path: Path,
    at_s: float,
    dest: Path,
    *,
    width: int = 480,
    ffmpeg: str | None = None,
    run: Runner = _run,
) -> None:
    """A small JPEG of the frame at `at_s` seconds."""
    exe = ffmpeg or find_tool("ffmpeg")
    args = [
        exe, "-v", "error", "-nostdin", "-y", "-ss", f"{max(0.0, at_s):.3f}", "-i", str(path),
        "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "4", str(dest),
    ]  # fmt: skip
    result = run(args, capture_output=True, check=False)
    if result.returncode != 0 or not dest.is_file():
        dest.unlink(missing_ok=True)
        raise MediaError(f"could not read a frame at {at_s:.1f} s from {path}: {_stderr(result)}")


def remux(
    src: Path,
    dest: Path,
    *,
    duration_s: float = 0.0,
    progress: Callable[[float], None] | None = None,
    ffmpeg: str | None = None,
) -> None:
    """Copy every stream into a new file without re-encoding (writes a fresh index).

    `progress` gets the seconds written so far (with `duration_s` known, the caller can
    show a share). Raises MediaError and removes `dest` if ffmpeg fails.
    """
    exe = ffmpeg or find_tool("ffmpeg")
    args = [
        exe, "-v", "error", "-nostdin", "-y", "-i", str(src),
        "-map", "0", "-c", "copy", "-progress", "pipe:1", "-nostats", str(dest),
    ]  # fmt: skip
    with tempfile.TemporaryFile() as err_file:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=err_file, creationflags=NO_WINDOW
        )
        assert proc.stdout is not None
        for raw in proc.stdout:
            key, _, value = raw.decode("ascii", "replace").strip().partition("=")
            if key == "out_time_us" and progress is not None and value.isdigit():
                progress(min(int(value) / 1e6, duration_s or float("inf")))
        code = proc.wait()
        if code != 0:
            err_file.seek(0)
            lines = err_file.read().decode("utf-8", "replace").strip().splitlines()
            dest.unlink(missing_ok=True)
            raise MediaError(f"ffmpeg could not remux {src}: {lines[-1] if lines else code}")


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


def preview_args(
    ffmpeg: str, src: Path, dest: Path, start_s: float, end_s: float, encoder: str
) -> list[str]:
    """Frame-accurate, browser-friendly re-encode (H.264 + AAC, at most 720p).

    Used for review segments: time 0 of the segment is exactly `start_s`, which the review
    page relies on to turn a playback position back into a time in the source video.
    """
    _check_span(start_s, end_s)
    quality = ["-cq", "28", "-preset", "p4"] if encoder == "h264_nvenc" else ["-crf", "26"]
    return [
        ffmpeg, "-v", "error", "-nostdin", "-y",
        "-ss", f"{start_s:.3f}", "-i", str(src), "-t", f"{end_s - start_s:.3f}",
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", "scale=-2:'min(720,ih)',format=yuv420p",
        "-c:v", encoder, *quality, "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", str(dest),
    ]  # fmt: skip


def render_preview(
    src: Path,
    dest: Path,
    start_s: float,
    end_s: float,
    *,
    ffmpeg: str | None = None,
    encoders: Sequence[str] = ("h264_nvenc", "libx264"),
    run: Runner = _run,
) -> str:
    """Render a review segment, trying GPU encoding first. Returns the encoder used."""
    exe = ffmpeg or find_tool("ffmpeg")
    dest.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for encoder in encoders:
        result = run(
            preview_args(exe, src, dest, start_s, end_s, encoder), capture_output=True, check=False
        )
        if result.returncode == 0:
            return encoder
        errors.append(f"{encoder}: {_stderr(result)}")
        dest.unlink(missing_ok=True)
    raise MediaError(f"could not render {dest.name}: " + "; ".join(errors))


def _check_span(start_s: float, end_s: float) -> None:
    if start_s < 0 or end_s <= start_s:
        raise ValueError(f"bad time span {start_s:.3f}..{end_s:.3f}")


def _stderr(result: subprocess.CompletedProcess[bytes]) -> str:
    text = (result.stderr or b"").decode("utf-8", "replace").strip()
    return text.splitlines()[-1] if text else f"exit code {result.returncode}"
