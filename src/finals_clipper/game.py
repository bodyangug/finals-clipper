"""Find the game: its process, its main window, whether it has focus, and where it is.

Only looks: it lists processes and asks Windows about top-level windows. It never opens the
game process, reads its memory or sends it input.
"""

from __future__ import annotations

import contextlib
import ctypes
import sys
import unicodedata
from ctypes import wintypes
from dataclasses import dataclass
from typing import TYPE_CHECKING

import psutil

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

Rect = tuple[int, int, int, int]  # left, top, right, bottom in virtual-desktop pixels


@dataclass(frozen=True, slots=True)
class Window:
    hwnd: int
    pid: int
    title: str
    client: Rect  # the area the game draws into
    monitor: Rect
    monitor_device: str  # e.g. \\.\DISPLAY1
    primary: bool
    minimized: bool

    @property
    def size(self) -> tuple[int, int]:
        return self.client[2] - self.client[0], self.client[3] - self.client[1]

    @property
    def fills_monitor(self) -> bool:
        """Fullscreen or borderless: the drawing area is the whole monitor."""
        return self.client == self.monitor

    def region_on_monitor(self) -> Rect | None:
        """The client area relative to its monitor, clipped to it (None if off-screen)."""
        ml, mt, mr, mb = self.monitor
        left, top = max(self.client[0], ml) - ml, max(self.client[1], mt) - mt
        right, bottom = min(self.client[2], mr) - ml, min(self.client[3], mb) - mt
        if right - left < 16 or bottom - top < 16:
            return None
        return left, top, right, bottom


@dataclass(frozen=True, slots=True)
class GameState:
    process_name: str  # the running one, or the names looked for (" / "-joined)
    pids: tuple[int, ...]
    window: Window | None
    foreground: bool  # the game's window has keyboard focus
    foreground_process: str | None  # what has focus otherwise

    @property
    def running(self) -> bool:
        return bool(self.pids)


def find_processes(
    names: Sequence[str], processes: Iterable[tuple[int, str]] | None = None
) -> list[tuple[int, str]]:
    """(pid, name) of running processes whose name is one of `names`, ignoring case."""
    wanted = {n.lower() for n in names}
    if processes is None:
        processes = (
            (p.info["pid"], p.info["name"] or "") for p in psutil.process_iter(["pid", "name"])
        )
    return sorted((pid, name) for pid, name in processes if name.lower() in wanted)


def clean_title(title: str) -> str:
    """Drop invisible format characters: the game pads "THE FINALS" with zero-width ones."""
    return "".join(c for c in title if unicodedata.category(c) != "Cf").strip()


def process_name(pid: int) -> str | None:
    try:
        return str(psutil.Process(pid).name())
    except (psutil.Error, ValueError):
        return None


class _WinApi:
    """The few user32 calls needed, typed. Created lazily: only exists on Windows."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("window lookup needs Windows")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        u = self.user32
        u.EnumWindows.argtypes = [_ENUM_PROC, wintypes.LPARAM]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.GetForegroundWindow.restype = wintypes.HWND
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromWindow.restype = wintypes.HMONITOR
        u.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MonitorInfoEx)]
        _make_dpi_aware()

    def windows_of(self, pids: set[int]) -> list[int]:
        found: list[int] = []

        def visit(hwnd: int, _: int) -> bool:
            pid = wintypes.DWORD()
            self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and self.user32.IsWindowVisible(hwnd):
                found.append(hwnd)
            return True

        self.user32.EnumWindows(_ENUM_PROC(visit), 0)
        return found

    def pid_of(self, hwnd: int) -> int:
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def describe(self, hwnd: int) -> Window | None:
        u = self.user32
        rect = wintypes.RECT()
        origin = wintypes.POINT(0, 0)
        if not u.GetClientRect(hwnd, ctypes.byref(rect)) or not u.ClientToScreen(
            hwnd, ctypes.byref(origin)
        ):
            return None
        client = (origin.x, origin.y, origin.x + rect.right, origin.y + rect.bottom)
        info = _MonitorInfoEx()
        info.cbSize = ctypes.sizeof(_MonitorInfoEx)
        monitor = u.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
        if not monitor or not u.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        m = info.rcMonitor
        length = u.GetWindowTextLengthW(hwnd)
        title = ctypes.create_unicode_buffer(length + 1)
        u.GetWindowTextW(hwnd, title, length + 1)
        return Window(
            hwnd=int(hwnd),
            pid=self.pid_of(hwnd),
            title=clean_title(title.value),
            client=client,
            monitor=(m.left, m.top, m.right, m.bottom),
            monitor_device=info.szDevice,
            primary=bool(info.dwFlags & _MONITORINFOF_PRIMARY),
            minimized=bool(u.IsIconic(hwnd)),
        )

    def foreground(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)


class _MonitorInfoEx(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_MONITOR_DEFAULTTONEAREST = 2
_MONITORINFOF_PRIMARY = 1
_api: _WinApi | None = None


def _make_dpi_aware() -> None:
    # Without this, a scaled desktop (125%, 150%) reports window and monitor sizes in
    # scaled units, which do not match the captured pixels.
    with contextlib.suppress(AttributeError, OSError):
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware


def _winapi() -> _WinApi:
    global _api
    if _api is None:
        _api = _WinApi()
    return _api


def pick_main_window(windows: Iterable[Window]) -> Window | None:
    """The game's main window: the largest visible one that is not minimised."""
    usable = [w for w in windows if w.size[0] > 0 and w.size[1] > 0]
    if not usable:
        return None
    return max(usable, key=lambda w: (not w.minimized, w.size[0] * w.size[1]))


def find_game(
    names: Sequence[str],
    *,
    processes_of: Callable[[Sequence[str]], list[tuple[int, str]]] = find_processes,
    api: _WinApi | None = None,
) -> GameState:
    found = processes_of(names)
    pids = [pid for pid, _ in found]
    name = " / ".join(names)
    try:
        win = api or _winapi()
    except OSError:
        if found:
            name = found[0][1]
        return GameState(name, tuple(pids), None, foreground=False, foreground_process=None)
    window = None
    if pids:
        described = (win.describe(h) for h in win.windows_of(set(pids)))
        window = pick_main_window(w for w in described if w is not None)
        owner = window.pid if window else pids[0]
        name = next(n for pid, n in found if pid == owner)
    focused = win.foreground()
    focused_pid = win.pid_of(focused) if focused else 0
    return GameState(
        process_name=name,
        pids=tuple(pids),
        window=window,
        foreground=bool(pids) and focused_pid in pids,
        foreground_process=process_name(focused_pid) if focused_pid else None,
    )
