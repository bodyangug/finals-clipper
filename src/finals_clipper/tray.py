"""The app in the notification area: no console window, a menu, and its state at a glance.

The icon's dot shows what the app is doing: grey, no game; blue, the game is on (waiting
for a match); red, a match is being clipped (recording or replay buffer); orange, something
needs a look (the status page says what). Hovering shows the session's own summary. The
menu opens the pages and the clip folder, turns starting with Windows on and off, and quits
the app (a recording or a replay buffer in progress is stopped as when closing the console).
"""

from __future__ import annotations

import logging
import os
import threading
import webbrowser
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageDraw

from finals_clipper import autostart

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
    tip = f"{TITLE}: {summary}"
    if len(tip) > TOOLTIP_MAX:
        tip = tip[: TOOLTIP_MAX - 1] + "…"
    return state, tip


def make_icon(state: str, size: int = 64) -> Image.Image:
    """A dark tile with a film frame and a dot in the state's colour."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 64
    d.rounded_rectangle((2 * s, 2 * s, 62 * s, 62 * s), radius=12 * s, fill=(28, 30, 36, 255))
    d.rounded_rectangle(
        (10 * s, 16 * s, 46 * s, 48 * s),
        radius=4 * s,
        outline=(235, 235, 235, 255),
        width=round(4 * s),
    )
    d.polygon([(22 * s, 24 * s), (22 * s, 40 * s), (35 * s, 32 * s)], fill=(235, 235, 235, 255))
    d.ellipse((40 * s, 36 * s, 60 * s, 56 * s), fill=(*COLORS.get(state, COLORS["idle"]), 255))
    return img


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
) -> None:
    """Show the icon until Quit (or `quit` is set); `base` is the app's local address."""
    import pystray

    def toggle_autostart(icon: Any, item: Any) -> None:
        try:
            if autostart.is_enabled():
                autostart.disable()
            else:
                autostart.enable(config_path)
        except (autostart.AutostartError, OSError) as exc:
            log.warning("starting with Windows: %s", exc)
            icon.notify(str(exc), TITLE)

    menu = pystray.Menu(
        pystray.MenuItem("Открыть", lambda: webbrowser.open(base + "/"), default=True),
        pystray.MenuItem("Записи", lambda: webbrowser.open(base + "/records")),
        pystray.MenuItem("Клипы", lambda: webbrowser.open(base + "/clips")),
        pystray.MenuItem("Папка клипов", lambda: open_folder(clip_dir())),
        pystray.MenuItem("Настройки", lambda: webbrowser.open(base + "/settings")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Запускать с Windows", toggle_autostart, checked=lambda item: autostart.is_enabled()
        ),
        pystray.MenuItem("Выход", lambda icon: icon.stop()),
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
        threading.Thread(target=refresh, name="tray", daemon=True).start()
        if quit is not None:  # a restart from the settings page takes the icon down too
            threading.Thread(
                target=lambda: quit.wait() and icon.stop(), name="tray-quit", daemon=True
            ).start()

    try:
        icon.run(setup=setup)
    finally:
        stop.set()
