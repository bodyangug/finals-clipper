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
DOCS = ("README.txt", "THIRD-PARTY-NOTICES.txt")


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
    parser.add_argument("--zip", action="store_true", help="also make dist/FinalsClipper-<v>.zip")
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
    for doc in DOCS:  # the player's guide and the licences, next to the exe
        shutil.copy2(HERE / doc, DIST / doc)
    copied = copy_licences(DIST / "licenses")
    print(f"licences: {copied} files in {DIST / 'licenses'}")
    if args.zip:
        made = make_zip(DIST, ROOT / "dist" / f"FinalsClipper-{version()}.zip")
        print(f"zip: {made} ({made.stat().st_size / 2**20:.0f} MB)")
    return 0


# The packages inside the exe, whose licence texts go with it (THIRD-PARTY-NOTICES.txt).
BUNDLED = (
    "numpy", "opencv-python", "pillow", "psutil", "pydantic", "pydantic-core", "pystray",
    "tomlkit", "websocket-client", "dxcam", "comtypes", "six", "typing-extensions",
    "annotated-types", "typing-inspection",
)  # fmt: skip
LICENCE_NAMES = ("licen", "copying", "notice", "authors")


def copy_licences(into: Path) -> int:
    """Every bundled package's licence files, and Python's, into `into`/<name>/."""
    from importlib import metadata

    if into.exists():
        shutil.rmtree(into)
    count = 0
    for name in BUNDLED:
        dist = metadata.distribution(name)
        folder = into / f"{name}-{dist.version}"
        for file in dist.files or []:
            if not any(mark in file.name.lower() for mark in LICENCE_NAMES):
                continue
            source = Path(str(file.locate()))
            if source.is_file():
                folder.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, folder / file.name)
                count += 1
    python = Path(sys.base_prefix) / "LICENSE.txt"
    if python.is_file():
        (into / "python").mkdir(parents=True, exist_ok=True)
        shutil.copy2(python, into / "python" / "LICENSE.txt")
        count += 1
    return count


def version() -> str:
    from importlib import metadata

    return metadata.version("finals-clipper")


def make_zip(folder: Path, dest: Path) -> Path:
    """`folder` zipped as one top folder of the same name (players unzip it anywhere)."""
    part = dest.with_suffix(".part")
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                zf.write(path, Path(folder.name) / path.relative_to(folder))
    part.replace(dest)
    return dest


if __name__ == "__main__":
    raise SystemExit(main())
