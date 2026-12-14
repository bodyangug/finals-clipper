from __future__ import annotations

import sys
import types
from typing import Any

import numpy as np
import pytest

from finals_clipper.capture import (
    RETRY_S,
    Monitor,
    Placement,
    ScreenSource,
    choose_target,
    crop_region,
)
from finals_clipper.game import (
    GameState,
    Window,
    clean_title,
    find_game,
    find_processes,
    pick_main_window,
)
from finals_clipper.ui.status import Level, check_game

DISPLAY1, DISPLAY2 = "\\\\.\\DISPLAY1", "\\\\.\\DISPLAY2"
MONITORS = [
    Monitor(0, 0, DISPLAY1, (2560, 1440), primary=True),
    Monitor(0, 1, DISPLAY2, (1080, 1920), primary=False),
]
MON1, MON2 = (0, 0, 2560, 1440), (-1080, -284, 0, 1636)


def window(
    client: tuple[int, int, int, int] = MON1,
    monitor: tuple[int, int, int, int] = MON1,
    device: str = DISPLAY1,
    *,
    hwnd: int = 1,
    minimized: bool = False,
) -> Window:
    return Window(hwnd, 42, "THE FINALS", client, monitor, device, device == DISPLAY1, minimized)


def state(win: Window | None, *, running: bool = True, foreground: bool = True) -> GameState:
    pids = (42,) if running else ()
    focus = None if foreground else "chrome.exe"
    return GameState("Discovery-d.exe", pids, win, foreground, focus)


# --- windows -------------------------------------------------------------------------------


def test_window_geometry() -> None:
    full = window()
    assert full.fills_monitor and full.size == (2560, 1440)
    assert full.region_on_monitor() == (0, 0, 2560, 1440)

    on_second = window((-1000, 0, -40, 540), MON2, DISPLAY2)
    assert not on_second.fills_monitor
    assert on_second.region_on_monitor() == (80, 284, 1040, 824)  # relative to the monitor

    half_off = window((2000, 100, 3000, 600))  # sticks out to the right
    assert half_off.region_on_monitor() == (2000, 100, 2560, 600)
    assert window((5000, 0, 6000, 500)).region_on_monitor() is None  # off this monitor


def test_pick_main_window_prefers_a_large_visible_one() -> None:
    small = window((0, 0, 400, 300), hwnd=1)
    big = window(hwnd=2)
    big_min = window(hwnd=3, minimized=True)
    assert pick_main_window([small, big_min, big]) is big
    assert pick_main_window([small, big_min]) is small
    assert pick_main_window([]) is None


NAMES = ("Discovery-d.exe", "Discovery.exe")


def test_find_processes_takes_any_name_ignoring_case() -> None:
    procs = [(1, "explorer.exe"), (9, "discovery.EXE"), (7, "Discovery-d.exe")]
    assert find_processes(NAMES, procs) == [(7, "Discovery-d.exe"), (9, "discovery.EXE")]


def test_clean_title_drops_zero_width_padding() -> None:
    assert clean_title("​​TH​E﻿ ​FIN﻿ALS") == "THE FINALS"


class FakeApi:
    def __init__(self, windows: dict[int, Window], focused: int) -> None:
        self.windows, self.focused = windows, focused

    def windows_of(self, pids: set[int]) -> list[int]:
        return [h for h, w in self.windows.items() if w.pid in pids]

    def describe(self, hwnd: int) -> Window | None:
        return self.windows.get(hwnd)

    def foreground(self) -> int:
        return self.focused

    def pid_of(self, hwnd: int) -> int:
        return self.windows[hwnd].pid if hwnd in self.windows else 0


def test_find_game_reports_window_and_focus() -> None:
    api: Any = FakeApi({5: window(hwnd=5)}, focused=5)
    # The launcher may still be alive next to the game: the window decides which one it is.
    running = [(3, "Discovery.exe"), (42, "Discovery-d.exe")]
    found = find_game(NAMES, processes_of=lambda names: running, api=api)
    assert found.running and found.foreground
    assert found.window is not None and found.window.hwnd == 5
    assert found.process_name == "Discovery-d.exe"

    gone = find_game(NAMES, processes_of=lambda names: [], api=api)
    assert not gone.running and gone.window is None and not gone.foreground
    assert gone.process_name == "Discovery-d.exe / Discovery.exe"


# --- the game card -------------------------------------------------------------------------


def test_check_game_levels() -> None:
    res = (2560, 1440)
    assert check_game(state(None, running=False), res).level is Level.OFF
    assert check_game(state(None), res).level is Level.WARN  # process without a window
    assert check_game(state(window(minimized=True)), res).level is Level.WARN

    ok = check_game(state(window(), foreground=False), res)
    assert ok.level is Level.OK
    assert "не в фокусе" in ok.summary
    assert ("в фокусе", "нет, в фокусе chrome.exe") in ok.details

    small = check_game(state(window((0, 0, 1920, 1080))), res)
    assert small.level is Level.OK  # templates are rescaled to the image
    assert ("шаблоны", "сняты под 2560×1440, масштабируются ×0.75") in small.details
    assert check_game(state(window((0, 0, 1920, 1080))), None).level is Level.OK


# --- what to capture -----------------------------------------------------------------------


def test_choose_target_follows_the_game() -> None:
    full = choose_target(state(window()), MONITORS)
    assert (full.monitor.name, full.region) == (DISPLAY1, None)
    assert "на весь экран" in full.label

    windowed = choose_target(state(window((-1000, 0, -40, 540), MON2, DISPLAY2)), MONITORS)
    assert (windowed.monitor.name, windowed.region) == (DISPLAY2, (80, 284, 1040, 824))
    assert "в окне 960×540" in windowed.label

    nothing = choose_target(state(None, running=False), MONITORS)
    assert (nothing.monitor.name, nothing.region) == (DISPLAY1, None)
    assert "игра не найдена" in nothing.label
    assert "свёрнута" in choose_target(state(window(minimized=True)), MONITORS).label
    with pytest.raises(OSError):
        choose_target(None, [])


class FakeCamera:
    def __init__(self, monitor: tuple[int, int], log: list[str]) -> None:
        self.monitor, self.log = monitor, log

    def grab(self, region: Any = None, new_frame_only: bool = True) -> np.ndarray | None:
        self.log.append(f"grab {self.monitor} {region}")
        if region is None:
            w, h = 64, 36
        else:
            w, h = region[2] - region[0], region[3] - region[1]
        return np.zeros((h, w, 3), dtype=np.uint8)

    def release(self) -> None:
        self.log.append(f"release {self.monitor}")


def test_screen_source_switches_monitor_when_the_game_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[str] = []
    fake = types.ModuleType("dxcam")

    def create(device_idx: int, output_idx: int, output_color: str) -> FakeCamera:
        log.append(f"create {output_idx} {output_color}")
        return FakeCamera((device_idx, output_idx), log)

    fake.create = create  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dxcam", fake)

    now = [0.0]
    states = iter([state(None, running=False), state(window((-1000, 0, -40, 540), MON2, DISPLAY2))])
    source = ScreenSource(
        NAMES,
        fps=10,
        relocate_every_s=0.25,
        locate=lambda name: next(states, state(window((-1000, 0, -40, 540), MON2, DISPLAY2))),
        monitors=lambda: MONITORS,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    frames = source.frames()
    got = [next(frames) for _ in range(5)]
    frames.close()

    assert [round(t, 1) for t, *_ in got] == [0.0, 0.1, 0.2, 0.3, 0.4]
    assert got[0][1].shape == (36, 64, 3)  # whole primary monitor (fake size)
    assert got[-1][1].shape == (540, 960, 3)  # the game window on the second monitor
    assert log[0] == "create 0 BGR"
    assert "release (0, 0)" in log and "create 1 BGR" in log
    assert log[-1] == "release (0, 1)"  # closing the stream releases the camera
    assert "в окне 960×540" in source.description


def test_screen_source_comes_back_after_the_display_mode_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[str] = []
    failing = [0]  # grabs still to fail

    class Camera(FakeCamera):
        def grab(self, region: Any = None, new_frame_only: bool = True) -> np.ndarray | None:
            if failing[0]:
                failing[0] -= 1
                log.append("grab failed")
                raise OSError("An on-going mode change prevented completion of the call.")
            return super().grab(region, new_frame_only)

    fake = types.ModuleType("dxcam")

    def create(device_idx: int, output_idx: int, output_color: str) -> FakeCamera:
        log.append("create")
        return Camera((device_idx, output_idx), log)

    fake.create = create  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dxcam", fake)

    now = [0.0]
    source = ScreenSource(
        NAMES,
        fps=10,
        locate=lambda name: state(None, running=False),
        monitors=lambda: MONITORS,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    frames = source.frames()
    assert next(frames)[0] == 0.0
    failing[0] = 2  # the mode change: this camera fails, and so does the first new one
    t, frame, _ = next(frames)
    assert "захват прервался" not in source.description  # back to the game's label
    frames.close()

    assert frame.shape == (36, 64, 3) and t >= 2 * RETRY_S
    assert log.count("create") == 3 and log.count("grab failed") == 2
    assert log.count("release (0, 0)") == 3  # each lost camera, then the last one on close


def test_crop_region_rounds_outwards_and_stays_inside() -> None:
    region, placement = crop_region((100, 50, 1380, 770), (0.3, 0.62, 0.56, 1.0))
    assert region == (100 + 384, 50 + 446, 100 + 717, 770)
    assert placement == Placement(1280, 720, 384, 446)
    assert crop_region((0, 0, 10, 10), (1.2, -1.0, 2.0, 0.0))[0] == (9, 0, 10, 1)


def test_screen_source_captures_only_the_band_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    fake = types.ModuleType("dxcam")
    fake.create = lambda device_idx, output_idx, output_color: FakeCamera((0, 0), log)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dxcam", fake)
    now = [0.0]
    source = ScreenSource(
        NAMES,
        fps=10,
        locate=lambda name: state(window((-1000, 0, -40, 540), MON2, DISPLAY2)),
        monitors=lambda: MONITORS,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    frames = source.frames()
    _, whole, placement = next(frames)
    assert whole.shape == (540, 960, 3) and placement is None
    source.crop_to((0.5, 0.5, 1.0, 1.0))
    _, band, placement = next(frames)
    assert band.shape == (270, 480, 3) and placement == Placement(960, 540, 480, 270)
    source.crop_to(None)
    assert next(frames)[1].shape == (540, 960, 3)
    frames.close()


def test_a_new_band_is_cut_from_the_last_frame_until_the_screen_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StillScreen(FakeCamera):  # like dxcam: no new frame, so nothing for a new region
        grabs = 0

        def grab(self, region: Any = None, new_frame_only: bool = True) -> np.ndarray | None:
            StillScreen.grabs += 1
            if StillScreen.grabs > 1:
                return None
            img = np.zeros((540, 960, 3), dtype=np.uint8)
            img[270:, 480:] = 200
            return img

    fake = types.ModuleType("dxcam")
    fake.create = lambda device_idx, output_idx, output_color: StillScreen((0, 0), [])  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dxcam", fake)
    now = [0.0]
    source = ScreenSource(
        NAMES,
        fps=10,
        locate=lambda name: state(window((-1000, 0, -40, 540), MON2, DISPLAY2)),
        monitors=lambda: MONITORS,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    frames = source.frames()
    next(frames)
    source.crop_to((0.5, 0.5, 1.0, 1.0))
    _, band, placement = next(frames)
    assert band.shape == (270, 480, 3) and (band == 200).all()
    assert placement == Placement(960, 540, 480, 270)
    frames.close()
