"""Sharing a clip: a copy small enough for Discord, the file in Explorer, the file on the
clipboard (Ctrl+V in Discord or a chat then attaches it)."""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from finals_clipper.media import NO_WINDOW, MediaError, find_tool, probe, run_tool

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path

    from finals_clipper.input_log import Change
    from finals_clipper.media import VideoInfo

log = logging.getLogger(__name__)

DISCORD_LIMIT = 10_000_000  # bytes: Discord's limit for an upload without Nitro
DISCORD_TARGET = 9_300_000  # what the bitrate aims at: muxing and the rate control's slack
AUDIO_KBPS = 96
MIN_VIDEO_KBPS = 250  # below this a clip is mush: too long for 10 MB
DISCORD_FOLDER = "Discord"
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")  # the clips' day folders
# H.264 plays everywhere Discord does (AV1 and HEVC do not embed on every client).
# libx264 is in a GPL ffmpeg; the exe's LGPL one has libopenh264 instead.
H264_ORDER = ("h264_nvenc", "h264_qsv", "h264_amf", "libx264", "libopenh264")


class ShareError(Exception):
    """The clip cannot be shared that way; the message is for the player."""


@dataclass(frozen=True, slots=True)
class Plan:
    height: int
    fps: int
    video_kbps: int


def plan(info: VideoInfo, budget: int = DISCORD_TARGET) -> Plan:
    """Size, frame rate and bitrate that fit `budget` bytes: lower bitrates get a smaller
    picture, which then looks better than a big blurred one."""
    duration = max(info.duration_s, 0.5)
    total_kbps = budget * 8 / 1000 / duration
    video = int(total_kbps - AUDIO_KBPS)
    if video < MIN_VIDEO_KBPS:
        raise ShareError(
            f"клип {info.duration_s:.0f} с слишком длинный для 10 МБ: обрежьте его до ~60 с"
        )
    if video >= 4500:
        height = 1080
    elif video >= 2000:
        height = 720
    elif video >= 900:
        height = 540
    else:
        height = 480
    height = min(height, info.height)
    fps = 60 if video >= 2000 and info.fps > 31 else 30
    return Plan(height - height % 2, min(fps, round(info.fps) or fps), video)


def video_args(encoder: str, kbps: int) -> list[str]:
    """Constant-bitrate H.264 args: the file's size is what matters here."""
    rate = ["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"]
    if encoder == "h264_nvenc":
        return ["-c:v", encoder, "-preset", "p5", "-rc", "cbr", *rate]
    if encoder == "h264_qsv":
        return ["-c:v", encoder, "-preset", "medium", *rate]
    if encoder == "h264_amf":
        return ["-c:v", encoder, "-rc", "cbr", *rate]
    if encoder == "libopenh264":
        return ["-c:v", encoder, "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k"]
    return ["-c:v", "libx264", "-preset", "veryfast", *rate]


def _run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return run_tool(args, timeout_s=600.0)


@functools.cache
def h264_encoder(ffmpeg: str) -> str:
    """The first H.264 encoder this machine's ffmpeg and GPU can run."""
    for encoder in H264_ORDER:
        args = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=black:s=1280x720:r=30", "-frames:v", "5",
            *video_args(encoder, 2000), "-f", "null", "-",
        ]  # fmt: skip
        try:
            if _run(args).returncode == 0:
                return encoder
        except OSError:
            break
    return "libx264"


@dataclass(frozen=True, slots=True)
class Keys:
    """The key overlay for a copy: the clip's key changes and where the overlay goes."""

    changes: Sequence[Change]
    position: str = "middle-left"


def out_width(info: VideoInfo, height: int) -> int:
    """The width ffmpeg's scale=-2:height gives."""
    return max(2, round(info.width * height / info.height / 2) * 2)


def discord_args(
    ffmpeg: str,
    src: Path,
    dst: Path,
    p: Plan,
    encoder: str,
    overlay: tuple[tuple[int, int], tuple[int, int]] | None = None,
) -> list[str]:
    """ffmpeg's arguments; with `overlay` ((width, height), (x, y)) a second input of raw
    RGBA frames comes on stdin and is laid over the video."""
    if overlay is None:
        video = ["-map", "0:v:0", "-vf", f"scale=-2:{p.height},fps={p.fps}"]
        extra_in: list[str] = []
    else:
        (w, h), (x, y) = overlay
        extra_in = ["-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w}x{h}", "-r", str(p.fps),
                    "-i", "pipe:0"]  # fmt: skip
        graph = (
            f"[0:v]scale=-2:{p.height},fps={p.fps},setpts=PTS-STARTPTS[v];"
            f"[1:v]setpts=PTS-STARTPTS[k];[v][k]overlay={x}:{y}:eof_action=pass[out]"
        )
        video = ["-filter_complex", graph, "-map", "[out]"]
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), *extra_in,
        *video, "-map", "0:a:0?", "-pix_fmt", "yuv420p",
        *video_args(encoder, p.video_kbps),
        "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ac", "2",
        "-movflags", "+faststart", str(dst),
    ]  # fmt: skip


def run_fed(
    args: Sequence[str], frames: Iterable[bytes], *, creationflags: int = NO_WINDOW
) -> subprocess.CompletedProcess[bytes]:
    """Run ffmpeg with `frames` written to its stdin."""
    proc = subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        creationflags=creationflags,
    )  # fmt: skip
    errors: list[bytes] = []
    reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)  # type: ignore[union-attr]
    reader.start()
    try:
        for frame in frames:  # an error making a frame stops ffmpeg: no half-drawn copy
            try:
                proc.stdin.write(frame)  # type: ignore[union-attr]
            except OSError:  # ffmpeg stopped early (a broken pipe): its error says why
                break
    except BaseException:
        proc.kill()
        raise
    finally:
        with contextlib.suppress(OSError):
            proc.stdin.close()  # type: ignore[union-attr]
    code = proc.wait()
    reader.join(timeout=5)
    return subprocess.CompletedProcess(args, code, b"", b"".join(errors))


def for_discord(
    clip: Path,
    folder: Path,
    *,
    ffmpeg: str | None = None,
    ffprobe: str | None = None,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[bytes]] = _run,
    run_fed: Callable[
        [Sequence[str], Iterable[bytes]], subprocess.CompletedProcess[bytes]
    ] = run_fed,
    encoder: str | None = None,
    keys: Keys | None = None,
) -> Path:
    """A copy of `clip` under 10 MB in `folder` (made once: a fresh copy is reused); with
    `keys`, the key overlay on it."""
    # The day's folder in the name: clips of different days may share a time of day.
    stem = f"{clip.parent.name}_{clip.stem}" if DAY.fullmatch(clip.parent.name) else clip.stem
    dst = folder / (f"{stem}.keys.mp4" if keys else f"{stem}.mp4")
    fresh = dst.is_file() and dst.stat().st_mtime >= clip.stat().st_mtime
    if fresh and dst.stat().st_size <= DISCORD_LIMIT:
        return dst
    try:
        info = probe(clip, ffprobe=ffprobe, measure_cut_off=False)
    except MediaError as exc:
        raise ShareError(f"не удалось прочитать клип: {exc}") from None
    small = clip.stat().st_size <= DISCORD_TARGET and clip.suffix.lower() == ".mp4"
    if small and info.codec == "h264" and keys is None:
        return clip  # already small and playable: shared as it is
    exe = ffmpeg or find_tool("ffmpeg")
    folder.mkdir(parents=True, exist_ok=True)
    enc = encoder or h264_encoder(exe)
    part = dst.with_name(dst.stem + ".part.mp4")
    budget = DISCORD_TARGET
    for _ in range(3):  # the rate control may overshoot: aim lower and again
        p = plan(info, budget)
        if keys is None:
            done = run(discord_args(exe, clip, part, p, enc))
        else:
            from finals_clipper.key_overlay import KeyOverlay, frames, overlay_height, placement

            pic = KeyOverlay(overlay_height(p.height))
            spot = placement((out_width(info, p.height), p.height), pic.size, keys.position)
            args = discord_args(exe, clip, part, p, enc, (pic.size, spot))
            try:
                done = run_fed(args, frames(keys.changes, info.duration_s, p.fps, pic))
            except Exception as exc:
                part.unlink(missing_ok=True)
                raise ShareError(f"схема клавиш не наложилась: {exc}") from None
        if done.returncode != 0:
            part.unlink(missing_ok=True)
            message = done.stderr.decode("utf-8", errors="replace").strip().splitlines()
            raise ShareError("ffmpeg: " + (message[-1] if message else "ошибка сжатия"))
        size = part.stat().st_size
        if size <= DISCORD_LIMIT:
            part.replace(dst)
            log.info("for Discord: %s (%.1f MB, %s, %s)", dst, size / 1e6, enc, p)
            return dst
        budget = int(budget * DISCORD_TARGET / size * 0.95)
    part.unlink(missing_ok=True)
    raise ShareError("не удалось уложить клип в 10 МБ")


def reveal(path: Path) -> None:
    """Explorer with the file selected."""
    if sys.platform != "win32":
        raise ShareError("только в Windows")
    # explorer's /select wants the path quoted after the comma: one string, as it is.
    subprocess.Popen(f'explorer /select,"{path}"')


# One clipboard item with both: the file (what Explorer's Copy puts there) and plain text.
# A chat that takes files attaches the clip; one that also takes text puts the caption in.
# The PowerShell variables are read from the environment, so no path is pasted into code.
_COPY_SCRIPT = """
Add-Type -AssemblyName System.Windows.Forms
$data = New-Object System.Windows.Forms.DataObject
$files = New-Object System.Collections.Specialized.StringCollection
foreach ($one in $env:FC_SHARE_FILES -split "`n") { if ($one) { [void]$files.Add($one) } }
$data.SetFileDropList($files)
if ($env:FC_SHARE_TEXT) {
    $data.SetText($env:FC_SHARE_TEXT, [System.Windows.Forms.TextDataFormat]::UnicodeText)
}
[System.Windows.Forms.Clipboard]::SetDataObject($data, $true)
"""


def copy_file(path: Path, caption: str = "") -> None:
    """The file on the clipboard, as Explorer's Copy does (Ctrl+V attaches it), with
    `caption` as its text."""
    copy_files([path], caption)


def copy_files(paths: Sequence[Path], caption: str = "") -> None:
    """Several files on the clipboard at once, as Explorer's Copy of a selection does."""
    if sys.platform != "win32":
        raise ShareError("только в Windows")
    if not paths:
        raise ShareError("нечего копировать")
    # A file name cannot hold a line break: one path a line.
    files = "\n".join(str(p) for p in paths)
    env = dict(os.environ, FC_SHARE_FILES=files, FC_SHARE_TEXT=caption)
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-Command", _COPY_SCRIPT],
        capture_output=True, check=False, creationflags=NO_WINDOW, env=env,
    )  # fmt: skip
    if done.returncode != 0:
        raise ShareError("не удалось скопировать файл в буфер обмена")
