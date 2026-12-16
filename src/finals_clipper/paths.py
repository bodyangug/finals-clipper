"""Where the app's files live, run from the project or as a built exe.

The user's files (config.toml, logs, scans) live in one folder of their own: %APPDATA%\\Finals
Clipper, or FINALS_CLIPPER_HOME. The app's own files (the detector's templates, the default
config) come with it: next to the code in the project, inside the bundle in the exe. A
config.toml in the current folder wins when run from the project, as before.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path, PureWindowsPath

HOME_ENV = "FINALS_CLIPPER_HOME"
APP_NAME = "Finals Clipper"
CONFIG_NAME = "config.toml"
_PROJECT = Path(__file__).resolve().parents[2]  # src/finals_clipper/paths.py -> the project


def frozen() -> bool:
    """True in the built exe (PyInstaller)."""
    return bool(getattr(sys, "frozen", False))


def app_home() -> Path:
    """The user's folder: config, logs, scan cache."""
    if override := os.environ.get(HOME_ENV):
        return Path(override)
    if appdata := os.environ.get("APPDATA"):
        return Path(appdata) / APP_NAME
    return Path.home() / ".finals-clipper"


def bundled_root() -> Path:
    """The app's own files: the bundle in the exe, the project when run from source."""
    meipass = getattr(sys, "_MEIPASS", None)
    return Path(meipass) if frozen() and meipass else _PROJECT


def bundled(relative: Path) -> Path | None:
    """The app's own copy of `relative` (e.g. templates/match_hud.png), if it has one."""
    path = bundled_root() / relative
    return path if path.is_file() else None


def default_config_path() -> Path:
    """config.toml here when run from the project and there is one; else the user's folder."""
    local = Path(CONFIG_NAME)
    if not frozen() and local.is_file():
        return local
    return app_home() / CONFIG_NAME


def videos_dir() -> Path:
    """The user's Videos folder where Windows keeps it (it may be moved to another drive or
    to OneDrive), else ~/Videos."""
    if sys.platform == "win32":
        import ctypes
        import uuid
        from ctypes import wintypes

        guid = uuid.UUID("18989B1D-99B5-455B-841C-AB7C74E4DDFC")  # FOLDERID_Videos
        folder_id = (ctypes.c_byte * 16).from_buffer_copy(guid.bytes_le)
        found = ctypes.c_wchar_p()
        try:
            ok = (
                ctypes.windll.shell32.SHGetKnownFolderPath(
                    ctypes.byref(folder_id), 0, wintypes.HANDLE(0), ctypes.byref(found)
                )
                == 0
            )
            if ok and found.value:
                return Path(found.value)
        except OSError:
            pass
        finally:
            if found:
                ctypes.windll.ole32.CoTaskMemFree(found)
    return Path.home() / "Videos"


def default_clip_dir() -> Path:
    """Where a new config puts the clips: the user's Videos folder."""
    return videos_dir() / APP_NAME


def inside(base: Path, relative: str) -> Path | None:
    """`relative` (a name from a request) as a path under `base`, or None if it could lead
    anywhere else. Checked by its text before the disk is touched: on Windows a path like
    `\\\\host\\share` would otherwise make the system connect to that host."""
    if not relative or "\0" in relative or ":" in relative:
        return None
    parts = PureWindowsPath(relative)
    if parts.drive or parts.root or ".." in parts.parts:
        return None
    root = base.resolve()
    path = (root / relative).resolve()
    return path if path.is_relative_to(root) and path != root else None


def within(base: Path, absolute: str) -> Path | None:
    """An absolute path from a request, if it is in `base` (checked by text first, as in
    `inside`)."""
    path = PureWindowsPath(absolute)
    root = PureWindowsPath(base.resolve())
    if not path.drive or path.drive.startswith("\\") or ".." in path.parts:
        return None
    if path.drive.lower() != root.drive.lower():
        return None
    try:
        relative = path.relative_to(root)
    except ValueError:
        # Not under the folder by its text (case may differ: Windows ignores it).
        parts, base_parts = [p.lower() for p in path.parts], [p.lower() for p in root.parts]
        if parts[: len(base_parts)] != base_parts:
            return None
        relative = PureWindowsPath(*path.parts[len(base_parts) :])
    return inside(base, str(relative))
