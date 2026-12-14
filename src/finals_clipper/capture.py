"""Screen capture: frames of the game as the player sees them (DXGI Desktop Duplication).

Passive: it copies what Windows composes for the monitor, the same way OBS's display
capture does. The game process is never touched.

`ScreenSource` follows the game: while the game window is found, it captures that window's
monitor and cuts out the window's drawing area, so ROI fractions are measured against the
game image even in windowed mode. Without the game, it captures the primary monitor.

The detector reads only a band of the screen (the popups and the death bar), so it can ask
for just that part with `crop_to`: the GPU then copies that band, not the whole frame, and
each frame comes with the `Placement` that says where it sits in the game image.

Windows takes the duplication away when the display mode changes (the monitor sleeps, the
resolution or HDR changes, a game goes exclusive fullscreen): DXGI then fails with
DXGI_ERROR_MODE_CHANGE_IN_PROGRESS or ACCESS_LOST. The camera is then made anew a moment
later, so the capture comes back on its own.
"""

from __future__ import annotations

import contextlib
import math
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from finals_clipper.game import GameState, find_game

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from numpy.typing import NDArray

    BgrFrame = NDArray[np.uint8]


RETRY_S = 2.0  # after a failed capture, try again this much later


@dataclass(frozen=True, slots=True)
class Monitor:
    device_idx: int
    output_idx: int
    name: str  # \\.\DISPLAY1
    size: tuple[int, int]
    primary: bool


@dataclass(frozen=True, slots=True)
class Placement:
    """Where a captured frame sits: a `left`, `top` crop of a `width` x `height` game image."""

    width: int
    height: int
    left: int
    top: int


Box = tuple[float, float, float, float]  # left, top, right, bottom as fractions of the image


def crop_region(
    base: tuple[int, int, int, int], box: Box
) -> tuple[tuple[int, int, int, int], Placement]:
    """The part `box` of the `base` region (on the monitor), rounded outwards."""
    left, top, right, bottom = base
    width, height = right - left, bottom - top
    x0 = max(0, min(width - 1, math.floor(box[0] * width)))
    y0 = max(0, min(height - 1, math.floor(box[1] * height)))
    x1 = max(x0 + 1, min(width, math.ceil(box[2] * width)))
    y1 = max(y0 + 1, min(height, math.ceil(box[3] * height)))
    return (left + x0, top + y0, left + x1, top + y1), Placement(width, height, x0, y0)


@dataclass(frozen=True, slots=True)
class Target:
    monitor: Monitor
    region: tuple[int, int, int, int] | None  # on the monitor; None = all of it
    label: str


def list_monitors() -> list[Monitor]:
    """Monitors as DXGI sees them, with the names Windows uses for them."""
    import dxcam

    factory: Any = vars(dxcam).get("__factory")
    found: list[Monitor] = []
    if factory is None:
        return found
    for d, outputs in enumerate(factory.outputs):
        for o, output in enumerate(outputs):
            meta = factory.output_metadata.get(output.devicename)
            found.append(
                Monitor(d, o, output.devicename, tuple(output.resolution), bool(meta and meta[1]))
            )
    return found


def choose_target(state: GameState | None, monitors: list[Monitor]) -> Target:
    if not monitors:
        raise OSError("no monitor found for screen capture")
    primary = next((m for m in monitors if m.primary), monitors[0])
    window = state.window if state else None
    if window is not None and not window.minimized:
        monitor = next((m for m in monitors if m.name == window.monitor_device), None)
        region = window.region_on_monitor()
        if monitor is not None and region is not None:
            w, h = window.size
            mode = "на весь экран" if window.fills_monitor else f"в окне {w}×{h}"
            short = monitor.name.removeprefix("\\\\.\\")
            full = region == (0, 0, *monitor.size)
            return Target(monitor, None if full else region, f"игра на {short}, {mode}")
    short = primary.name.removeprefix("\\\\.\\")
    reason = "игра свёрнута" if window is not None else "игра не найдена"
    return Target(primary, None, f"основной монитор {short} ({reason})")


def _cut(last: tuple[tuple[int, int, int, int], Any], region: tuple[int, int, int, int]) -> Any:
    (left, top, right, bottom), frame = last
    if region[0] < left or region[1] < top or region[2] > right or region[3] > bottom:
        return None
    return frame[region[1] - top : region[3] - top, region[0] - left : region[2] - left]


class ScreenSource:
    def __init__(
        self,
        process_names: Sequence[str],
        *,
        fps: float = 10.0,
        relocate_every_s: float = 2.0,
        locate: Callable[[Sequence[str]], GameState] = find_game,
        monitors: Callable[[], list[Monitor]] = list_monitors,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive")
        self._name, self._fps, self._every = tuple(process_names), fps, relocate_every_s
        self._locate, self._monitors = locate, monitors
        self._clock, self._sleep = clock, sleep
        self._label = "экран: запуск…"
        self._box: Box | None = None
        self._lock = threading.Lock()

    @property
    def description(self) -> str:
        with self._lock:
            return self._label

    def crop_to(self, box: Box | None) -> None:
        """Capture only `box` of the game image from the next frame on; None: all of it."""
        with self._lock:
            self._box = box

    def frames(self) -> Generator[tuple[float, BgrFrame, Placement | None]]:
        """`(seconds, BGR frame, placement)`; placement None: the frame is the whole image."""
        import dxcam

        monitors = self._monitors()
        camera: Any = None
        current: Monitor | None = None
        last: tuple[tuple[int, int, int, int], Any] | None = None  # (region, frame) last grabbed
        target: Target | None = None
        start = next_tick = self._clock()
        next_locate = start
        try:
            while True:
                now = self._clock()
                try:
                    if now >= next_locate:
                        next_locate = now + self._every
                        target = choose_target(self._locate(self._name), monitors)
                        with self._lock:
                            self._label = target.label
                        if target.monitor != current:
                            if camera is not None:
                                camera.release()
                                camera = None
                            current, last = None, None
                            camera = dxcam.create(
                                device_idx=target.monitor.device_idx,
                                output_idx=target.monitor.output_idx,
                                output_color="BGR",
                            )
                            current = target.monitor
                    assert camera is not None and target is not None
                    with self._lock:
                        box = self._box
                    region, placement = target.region, None
                    if box is not None:
                        base = target.region or (0, 0, *target.monitor.size)
                        region, placement = crop_region(base, box)
                    frame = camera.grab(region=region, new_frame_only=False)
                    wanted = region or (0, 0, *target.monitor.size)
                    if frame is not None:
                        last = (wanted, frame)
                    elif last is not None:
                        # A new region gets a frame only once the screen changes: until then
                        # cut it out of the last frame, if that one holds it.
                        frame = _cut(last, wanted)
                except Exception as exc:  # DXGI and COM raise many kinds: start over
                    with self._lock:
                        self._label = f"экран: захват прервался, повтор ({exc})"
                    if camera is not None:
                        with contextlib.suppress(Exception):  # already lost
                            camera.release()
                    camera, current, last = None, None, None
                    self._sleep(RETRY_S)
                    with contextlib.suppress(Exception):  # still switching: keep the old list
                        monitors = self._monitors()  # outputs may have come and gone
                    next_locate = next_tick = self._clock()
                    continue
                if frame is not None:
                    yield now - start, np.asarray(frame, dtype=np.uint8), placement
                next_tick += 1.0 / self._fps
                delay = next_tick - self._clock()
                if delay > 0:
                    self._sleep(delay)
                else:
                    next_tick = self._clock()  # running late: do not try to catch up
        finally:
            if camera is not None:
                camera.release()
