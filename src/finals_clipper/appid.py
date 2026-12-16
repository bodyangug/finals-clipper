"""The app's name on Windows notifications ("Finals Clipper", not "Python").

Windows names a notification after the app it comes from: by default the process's exe, which
is python(w).exe when run from source. The tray sets the process's AppUserModelID and
registers its display name and icon for the current user, as unpackaged apps do:
HKCU\\Software\\Classes\\AppUserModelId\\<id>. Nothing here ever raises: a notification with
a plain name is no reason to fail.
"""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

log = logging.getLogger(__name__)

APP_ID = "FinalsClipper.App"
DISPLAY_NAME = "Finals Clipper"
KEY = rf"Software\Classes\AppUserModelId\{APP_ID}"


def _write_registry(values: dict[str, str]) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY) as key:
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def _set_process_id(app_id: str) -> None:
    import ctypes

    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)


def register(
    icon: Path | None,
    *,
    write: Callable[[dict[str, str]], None] | None = None,
    set_id: Callable[[str], None] | None = None,
) -> bool:
    """Name this process "Finals Clipper" for Windows; True if it worked."""
    if sys.platform != "win32" and write is None:
        return False
    values = {"DisplayName": DISPLAY_NAME}
    if icon is not None and icon.is_file():
        values["IconUri"] = str(icon)
    try:
        (write or _write_registry)(values)
        (set_id or _set_process_id)(APP_ID)
    except Exception as exc:
        log.warning("notifications keep the default app name: %s", exc)
        return False
    return True


def icon_file(folder: Path, render: Callable[[], object]) -> Path | None:
    """The icon as a PNG in `folder`, made once (`render` gives a PIL image)."""
    path = folder / "icon.png"
    try:
        if not path.is_file():
            folder.mkdir(parents=True, exist_ok=True)
            render().save(path)  # type: ignore[attr-defined]
    except Exception as exc:
        log.debug("no icon for notifications: %s", exc)
        return None
    return path
