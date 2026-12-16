"""Build dist/FinalsClipper/FinalsClipper.exe: `uv run python packaging/build.py`.

ffmpeg comes with the app, in dist/FinalsClipper/ffmpeg: an LGPL build with shared
libraries (ffmpeg and ffprobe share ~100 MB of DLLs instead of ~130 MB each), with NVENC,
AMF and CUDA decoding. It is taken from packaging/ffmpeg if that folder is there; else
the pinned archive below is downloaded once into it (checked against its SHA-256).
`--ffmpeg DIR` uses another folder holding ffmpeg.exe, ffprobe.exe and their DLLs.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

from finals_clipper.tray import make_icon

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DIST = ROOT / "dist" / "FinalsClipper"

# BtbN/FFmpeg-Builds, release 9.1, LGPL, shared (2026-12-15). Source: github.com/FFmpeg/FFmpeg
# at the tag in the name; build scripts: github.com/BtbN/FFmpeg-Builds.
FFMPEG_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-12-15-12-47/"
    "ffmpeg-n9.1-36-g6a99270c64-win64-lgpl-shared-9.1.zip"
)
FFMPEG_SHA256 = "4a4ab99b0c347f704b1fbe8da31b162f58c336dfd19e4b1a496f63496cad70a0"
FFMPEG_DIR = HERE / "ffmpeg"  # not in git
NEEDED = ("ffmpeg.exe", "ffprobe.exe")


def fetch_ffmpeg(into: Path) -> None:
    """Download the pinned build and keep ffmpeg, ffprobe, their DLLs and the licence."""
    archive = HERE / ".cache" / FFMPEG_URL.rsplit("/", 1)[1]
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.is_file():
        print(f"downloading {FFMPEG_URL}", flush=True)
        part = archive.with_suffix(".part")
        urllib.request.urlretrieve(FFMPEG_URL, part)  # a pinned https URL, checked below
        part.replace(archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != FFMPEG_SHA256:
        archive.unlink()
        raise SystemExit(f"{archive.name}: SHA-256 {digest}, expected {FFMPEG_SHA256}")
    into.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            name = Path(member.filename).name
            keep = name in NEEDED or name.lower().endswith(".dll") or name == "LICENSE.txt"
            if member.is_dir() or not keep:
                continue
            (into / name).write_bytes(zf.read(member))
    (into / "SOURCE.txt").write_text(
        "FFmpeg 9.1, LGPL v2.1 or later, built by BtbN/FFmpeg-Builds (shared libraries).\n"
        f"Archive: {FFMPEG_URL}\n"
        "Source code: https://github.com/FFmpeg/FFmpeg (tag n9.1) and "
        "https://github.com/BtbN/FFmpeg-Builds for the build scripts.\n",
        encoding="utf-8",
    )


def ffmpeg_folder(given: Path | None) -> Path:
    folder = given or FFMPEG_DIR
    if given is None and not all((folder / n).is_file() for n in NEEDED):
        fetch_ffmpeg(folder)
    missing = [n for n in NEEDED if not (folder / n).is_file()]
    if missing:
        raise SystemExit(f"{folder}: no {', '.join(missing)}")
    return folder


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", type=Path, help="folder with ffmpeg.exe, ffprobe.exe, DLLs")
    args = parser.parse_args()
    ffmpeg = ffmpeg_folder(args.ffmpeg)

    mark = make_icon("idle", 256)
    mark.save(HERE / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (256, 256)])
    spec = HERE / "finals-clipper.spec"
    args_ = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(spec)]
    code = subprocess.call(args_, cwd=ROOT)
    if code != 0:
        return code
    shutil.copytree(ffmpeg, DIST / "ffmpeg", dirs_exist_ok=True)  # next to the exe
    print(f"ffmpeg from {ffmpeg} -> {DIST / 'ffmpeg'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
