"""Starting with Windows: a shortcut in the user's Startup folder.

The shortcut runs the app in the notification area (`tray`) with `pythonw.exe`, so no
console window opens. It is created by the app itself (the tray menu, or
`finals-clipper autostart on`), with Windows' own shortcut object through PowerShell; the
paths go in as environment variables, never pasted into the script.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    Run = Callable[[list[str], dict[str, str]], subprocess.CompletedProcess[bytes]]

SHORTCUT = "Finals Clipper.lnk"

_CREATE = (
    "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:FC_LINK); "
    "$s.TargetPath = $env:FC_TARGET; $s.Arguments = $env:FC_ARGS; "
    "$s.WorkingDirectory = $env:FC_DIR; $s.Description = 'Finals Clipper'; "
    "$s.WindowStyle = 7; $s.Save()"
)


class AutostartError(Exception):
    pass


def startup_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise AutostartError("APPDATA is not set: no Startup folder")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def shortcut_path(folder: Path | None = None) -> Path:
    return (folder or startup_dir()) / SHORTCUT


def launch_command(config_path: Path) -> tuple[Path, list[str], Path]:
    """`(program, arguments, working folder)` that start the app in the tray."""
    if getattr(sys, "frozen", False):  # the built exe: no Python to name
        exe = Path(sys.executable)
        return exe, ["--config", str(config_path.resolve()), "tray"], config_path.resolve().parent
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    program = windowless if windowless.is_file() else python
    args = ["-m", "finals_clipper", "--config", str(config_path.resolve()), "tray"]
    return program, args, config_path.resolve().parent


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0  # PowerShell
    return subprocess.run(args, capture_output=True, check=False, env=env, creationflags=flags)


def enable(config_path: Path, *, folder: Path | None = None, run: Run = _run) -> Path:
    """Create (or replace) the Startup shortcut; returns its path."""
    link = shortcut_path(folder)
    link.parent.mkdir(parents=True, exist_ok=True)
    program, args, workdir = launch_command(config_path)
    env = {
        **os.environ,
        "FC_LINK": str(link),
        "FC_TARGET": str(program),
        "FC_ARGS": subprocess.list2cmdline(args),
        "FC_DIR": str(workdir),
    }
    command = ["powershell", "-NoProfile", "-NonInteractive", "-Command", _CREATE]
    result = run(command, env)
    if result.returncode != 0 or not link.is_file():
        err = result.stderr.decode("utf-8", "replace").strip() if result.stderr else ""
        raise AutostartError(f"could not create {link}: {err or 'PowerShell failed'}")
    return link


def disable(folder: Path | None = None) -> bool:
    """Remove the Startup shortcut; False if there was none."""
    link = shortcut_path(folder)
    if not link.exists():
        return False
    link.unlink()
    return True


def is_enabled(folder: Path | None = None) -> bool:
    try:
        return shortcut_path(folder).is_file()
    except AutostartError:
        return False
