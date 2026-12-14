"""The OBS WebSocket password as a Windows user environment variable, set from the page.

The password never goes into a file of the app's or back to the page: it is written to
HKCU\\Environment (where `setx` puts it), so apps started later see it, and into this
process's environment, so the running app uses it at once. The page only learns whether
it is set.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KEY = "Environment"


def _check_name(name: str) -> None:
    if not NAME.match(name):
        raise ValueError(f"имя переменной {name!r} недопустимо")


def _write_registry(name: str, value: str | None) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
        if value is None:
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteValue(key, name)
        else:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    # Tell Explorer, so programs started from it from now on get the new environment.
    hwnd_broadcast, wm_settingchange, smto_abortifhung = 0xFFFF, 0x001A, 0x0002
    result = ctypes.c_ulong()
    ctypes.windll.user32.SendMessageTimeoutW(
        hwnd_broadcast, wm_settingchange, 0, "Environment", smto_abortifhung, 2000,
        ctypes.byref(result),
    )  # fmt: skip


def _read_registry(name: str) -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            value, _ = winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return False
    return bool(value)


def set_user_var(
    name: str, value: str, *, write: Callable[[str, str | None], None] | None = None
) -> None:
    """Set (or, with an empty value, remove) the user variable `name`, here and for later."""
    _check_name(name)
    if "\x00" in value:
        raise ValueError("недопустимый символ в значении")
    if write is None:
        if sys.platform != "win32":
            raise OSError("переменные пользователя задаются так только в Windows")
        write = _write_registry
    write(name, value or None)
    if value:
        os.environ[name] = value
    else:
        os.environ.pop(name, None)


def describe(name: str, *, stored: Callable[[str], bool] | None = None) -> dict[str, bool]:
    """Whether `name` is set: in this process, and as a user variable for programs started later."""
    _check_name(name)
    if stored is None:
        stored = _read_registry if sys.platform == "win32" else (lambda _: False)
    return {"here": bool(os.environ.get(name)), "saved": stored(name)}
