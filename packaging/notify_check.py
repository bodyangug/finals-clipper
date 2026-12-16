"""Show one notification the way the tray app does (app id, name, icon), then exit.

Checks by eye that Windows names it "Finals Clipper", not "Python":
    .venv\\Scripts\\pythonw.exe packaging\\notify_check.py
"""

from __future__ import annotations

import time

import pystray

from finals_clipper import appid, notify
from finals_clipper.paths import app_home
from finals_clipper.tray import TITLE, make_icon


def main() -> None:
    appid.register(appid.icon_file(app_home(), lambda: make_icon("idle", 256)))
    icon = pystray.Icon("finals-clipper-check", make_icon("idle"), TITLE)

    def setup(icon: pystray.Icon) -> None:
        icon.visible = True
        notify.set_sink(lambda title, text: icon.notify(text, title))
        notify.notify("Проверка уведомления", "Матч закончился: 3 клипа: 2 килла, 1 ассист")
        time.sleep(8)
        icon.remove_notification()
        icon.stop()

    icon.run(setup=setup)


if __name__ == "__main__":
    main()
