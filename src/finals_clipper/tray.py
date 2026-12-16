"""The app in the notification area: no console window, a menu, and its state at a glance.

The icon's dot shows what the app is doing: grey, no game; blue, the game is on (waiting
for a match); red, a match is being clipped (recording or replay buffer); orange, something
needs a look (the status page says what). Hovering shows the session's own summary. The
menu opens the pages and the clip folder, turns starting with Windows on and off, and quits
the app (a recording or a replay buffer in progress is stopped as when closing the console).
"""

from __future__ import annotations

import logging
import math
import os
import threading
import webbrowser
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageDraw

from finals_clipper import autostart, notify
from finals_clipper.i18n import tr

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

log = logging.getLogger(__name__)

TITLE = "Finals Clipper"
POLL_S = 3.0
TOOLTIP_MAX = 120  # Windows cuts a tray tooltip at 127 characters

COLORS = {
    "idle": (140, 140, 140),
    "game": (60, 140, 230),
    "clipping": (230, 50, 50),
    "attention": (240, 150, 30),
}
AMBER = (245, 184, 61)  # the mark's colours (the UI's accent)
TRACK = (106, 113, 128)
RING_R = 23  # the mark's ring, in a 64 x 64 grid
SUPERSAMPLE = 4


def tray_state(payload: dict[str, Any]) -> tuple[str, str]:
    """`(colour key, tooltip)` from the status page's payload."""
    checks = {c["key"]: c for c in payload.get("checks", [])}
    session, game = checks.get("session"), checks.get("game")
    summary = session["summary"] if session else "нет конфига"
    if session and session["level"] in ("warn", "error"):
        state = "attention"
    elif session and summary.startswith(("матч идёт", "пишет")):
        state = "clipping"
    elif game and game["level"] == "ok" and game["summary"].startswith("запущена"):
        state = "game"
    else:
        state = "idle"
    tip = f"{TITLE}: {tr(summary)}"
    if len(tip) > TOOLTIP_MAX:
        tip = tip[: TOOLTIP_MAX - 1] + "…"
    return state, tip


def make_icon(state: str, size: int = 64) -> Image.Image:
    """The app's mark for the tray, and a dot in the state's colour.

    The mark ("Момент", 2026-12-16): a ring, the replay buffer running all match, with an
    amber arc, a moment saved from it. In the tray it goes without its tile, ticks and play
    sign, which do not survive 16 px. Drawn 4x larger and scaled down: PIL's arcs have no
    anti-aliasing of their own.
    """
    big = size * SUPERSAMPLE
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = big / 64  # drawn in a 64 x 64 grid

    def arc(start: float, end: float, width: float, colour: tuple[int, int, int]) -> None:
        outer = (RING_R + width / 2) * u  # PIL lays the width inwards from the box
        box = (32 * u - outer, 32 * u - outer, 32 * u + outer, 32 * u + outer)
        d.arc(box, start, end, fill=(*colour, 255), width=round(width * u))

    def disc(x: float, y: float, r: float, fill: tuple[int, int, int, int]) -> None:
        d.ellipse(((x - r) * u, (y - r) * u, (x + r) * u, (y + r) * u), fill=fill)

    arc(72, 286, 7, TRACK)  # from under the dot round to the amber arc
    arc(195, 295, 15, AMBER)
    for angle in (195, 295):  # round ends
        a = math.radians(angle)
        disc(32 + RING_R * math.cos(a), 32 + RING_R * math.sin(a), 7.5, (*AMBER, 255))
    disc(50, 46, 13, (0, 0, 0, 0))  # a clear margin round the dot
    disc(50, 46, 10, (*COLORS.get(state, COLORS["idle"]), 255))
    return img.resize((size, size), Image.Resampling.LANCZOS)


def open_folder(path: Path | None) -> None:
    if path is None:
        return
    path.mkdir(parents=True, exist_ok=True)
    os.startfile(path)  # Windows only, as the tray is


def run_tray(
    base: str,
    payload: Callable[[], dict[str, Any]],
    *,
    config_path: Path,
    clip_dir: Callable[[], Path | None],
    quit: threading.Event | None = None,
    developer: Callable[[], bool] = lambda: False,
    report: Callable[[], Path] | None = None,
) -> None:
    """Show the icon until Quit (or `quit` is set); `base` is the app's local address."""
    import pystray

    from finals_clipper import appid
    from finals_clipper.paths import app_home

    # Before the icon exists: Windows names its notifications after the process's app id.
    appid.register(appid.icon_file(app_home(), lambda: make_icon("idle", 256)))

    def toggle_autostart(icon: Any, item: Any) -> None:
        try:
            if autostart.is_enabled():
                autostart.disable()
            else:
                autostart.enable(config_path)
        except (autostart.AutostartError, OSError) as exc:
            log.warning("starting with Windows: %s", exc)
            icon.notify(tr(str(exc)), TITLE)

    def make_report(icon: Any) -> None:
        if report is None:
            return
        try:
            report()  # shown in Explorer
        except Exception as exc:
            log.exception("tray: no problem report")
            icon.notify(tr(f"Отчёт не собран: {exc}"), TITLE)

    menu = pystray.Menu(
        pystray.MenuItem(tr("Открыть"), lambda: webbrowser.open(base + "/"), default=True),
        pystray.MenuItem(
            tr("Записи"),
            lambda: webbrowser.open(base + "/records"),
            visible=lambda item: developer(),
        ),
        pystray.MenuItem(tr("Клипы"), lambda: webbrowser.open(base + "/clips")),
        pystray.MenuItem(tr("Папка клипов"), lambda: open_folder(clip_dir())),
        pystray.MenuItem(tr("Настройки"), lambda: webbrowser.open(base + "/settings")),
        pystray.MenuItem(tr("Сообщить о проблеме"), make_report, visible=report is not None),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            tr("Запускать с Windows"), toggle_autostart, checked=lambda item: autostart.is_enabled()
        ),
        pystray.MenuItem(tr("Выход"), lambda icon: icon.stop()),
    )
    icon = pystray.Icon("finals-clipper", make_icon("idle"), TITLE, menu)
    stop = threading.Event()

    def refresh() -> None:
        shown = "idle"
        while True:
            try:
                state, tip = tray_state(payload())
                if state != shown:
                    icon.icon, shown = make_icon(state), state
                icon.title = tip
            except Exception:  # the icon must keep running
                log.exception("tray: could not read the app's state")
            if stop.wait(POLL_S):
                return

    def setup(icon: Any) -> None:
        icon.visible = True
        notify.set_sink(lambda title, text: icon.notify(text, title))
        threading.Thread(target=refresh, name="tray", daemon=True).start()
        if quit is not None:  # a restart from the settings page takes the icon down too
            threading.Thread(
                target=lambda: quit.wait() and icon.stop(), name="tray-quit", daemon=True
            ).start()

    try:
        icon.run(setup=setup)
    finally:
        notify.set_sink(None)
        stop.set()
