"""Where the app's files live, run from the project or as a built exe.

The user's files (config.toml, logs, scans) live in one folder of their own: %APPDATA%\\Finals
Clipper, or FINALS_CLIPPER_HOME. The app's own files (the detector's templates, the default
config) come with it: next to the code in the project, inside the bundle in the exe. A
config.toml in the current folder wins when run from the project, as before.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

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


def default_clip_dir() -> Path:
    """Where a new config puts the clips: the user's Videos folder."""
    return Path.home() / "Videos" / APP_NAME
