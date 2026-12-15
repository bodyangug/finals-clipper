"""Starting OBS hidden for a game session and closing it again, the way a user would.

* OBS is started **detached** from this process: its own process group, no console, out of
  any job object. An OBS started from a terminal tab once died with the tab mid-recording
  (2026-12-11), leaving a file with no index.
* It starts minimised to the tray with the clipper's profile and scene collection, without
  the updater and the missing-files dialog: nothing may pop up while the game runs.
* It is closed with a normal close request (`taskkill` without `/F`, i.e. WM_CLOSE), never
  killed: OBS 33 has no switch to skip its unclean-shutdown check, so after a kill the next
  start would stop at a "run in safe mode?" question nobody sees. For the same reason a
  launch is refused while that check is pending (OBS crashed last time).
* Only an OBS this launcher started is ever closed; one the user opened is left alone.
* OBS can hang in its shutdown: obs-websocket waits for every client to answer the close
  handshake, and an idle client (a page that polls OBS) never does. By then OBS has already
  removed its unclean-shutdown marker, so ending the process is safe and the next start is
  normal (checked live 2026-12-12). While the marker is still there it is never ended.

Checked live on OBS 33.0.3: WebSocket up 1.5 s after the start, closed cleanly 1 s after
the request, with the unclean-shutdown marker gone.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import psutil

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from finals_clipper.config import ObsProcessConfig

log = logging.getLogger(__name__)

OBS_PROCESS = "obs64.exe"
OBS_SWITCHES = ("--minimize-to-tray", "--disable-updater", "--disable-missing-files-check")
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
_CONSOLE_ENCODING = "oem" if os.name == "nt" else "utf-8"  # what taskkill writes in


class ObsLaunchError(Exception):
    pass


def obs_pids() -> list[int]:
    pids = []
    for proc in psutil.process_iter(["name"]):
        if (proc.info.get("name") or "").lower() == OBS_PROCESS:
            pids.append(proc.pid)
    return pids


def sentinel_dir() -> Path | None:
    """Where OBS marks a running instance; a marker left behind means it did not exit cleanly."""
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "obs-studio" / ".sentinel" if appdata else None


def crashed_last_time(sentinel: Path | None) -> bool:
    """True if OBS will ask about safe mode on its next start (ask while it is not running)."""
    return sentinel is not None and sentinel.is_dir() and any(sentinel.iterdir())


def spawn_detached(args: Sequence[str], cwd: Path) -> int:
    """Start a process that outlives this one and its console; returns its pid."""
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
    for creationflags in (flags, flags & ~CREATE_BREAKAWAY_FROM_JOB):
        try:
            proc = subprocess.Popen(
                list(args),
                cwd=cwd,
                creationflags=creationflags,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except PermissionError:
            continue  # the job we run in forbids breakaway: still detach from the console
        return proc.pid
    raise ObsLaunchError("Windows refused to start OBS")


def end_process(pid: int) -> None:
    with contextlib.suppress(psutil.NoSuchProcess):
        psutil.Process(pid).kill()


def request_close(pid: int) -> None:
    """Ask a GUI process to close (WM_CLOSE to its windows), as its close button would."""
    done = subprocess.run(
        ["taskkill", "/PID", str(pid)],
        capture_output=True,
        check=False,
        creationflags=CREATE_NO_WINDOW,
    )
    if done.returncode != 0:  # OBS once ignored the request (2026-12-16); keep the reason
        reason = (done.stderr or done.stdout).decode(_CONSOLE_ENCODING, "replace").strip()
        log.warning("close request to pid %s refused (%s): %s", pid, done.returncode, reason)


class ObsLauncher:
    def __init__(
        self,
        config: ObsProcessConfig,
        *,
        pids: Callable[[], list[int]] = obs_pids,
        spawn: Callable[[Sequence[str], Path], int] = spawn_detached,
        close: Callable[[int], None] = request_close,
        kill: Callable[[int], None] = end_process,
        sentinel: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._pids = pids
        self._spawn = spawn
        self._close = close
        self._kill = kill
        self._sentinel = sentinel if sentinel is not None else sentinel_dir()
        self._clock = clock
        self._sleep = sleep
        self.launched: int | None = None  # pid of the OBS this launcher started

    def running(self) -> bool:
        return bool(self._pids())

    def owns(self) -> bool:
        """The OBS this launcher started is still running."""
        return self.launched is not None and self.launched in self._pids()

    def ensure_running(self) -> bool:
        """Start OBS unless one is running; True if this call started it."""
        if self._pids():
            return False
        exe = self.config.exe
        if not exe.is_file():
            raise ObsLaunchError(f"OBS не найден: {exe}")
        if crashed_last_time(self._sentinel):
            raise ObsLaunchError(
                "OBS в прошлый раз закрылся аварийно и при запуске спросит про безопасный "
                "режим, а скрытый OBS этот вопрос никому не покажет. Откройте OBS один раз "
                "сами, ответьте «Нет» и закройте его."
            )
        args = [
            str(exe),
            *OBS_SWITCHES,
            "--profile",
            self.config.profile,
            "--collection",
            self.config.collection,
        ]
        self.launched = self._spawn(args, exe.parent)  # OBS finds its data next to the exe
        log.info("started OBS (pid %s) minimised to the tray", self.launched)
        return True

    def close(self, timeout_s: float = 20.0) -> bool:
        """Close the OBS this launcher started; True once it has exited.

        Killed only if it hangs after its shutdown has removed the unclean-shutdown marker.
        """
        pid = self.launched
        if pid is None:
            return False
        if pid not in self._pids():
            self.launched = None
            return True
        self._close(pid)
        deadline = self._clock() + timeout_s
        while self._clock() < deadline:
            if pid not in self._pids():
                log.info("OBS (pid %s) closed", pid)
                self.launched = None
                return True
            self._sleep(0.5)
        if crashed_last_time(self._sentinel):
            log.warning("OBS (pid %s) did not close within %.0f s; left running", pid, timeout_s)
            return False
        log.warning(
            "OBS (pid %s) hung in its shutdown (a WebSocket client did not let go); ended it",
            pid,
        )
        self._kill(pid)
        self.launched = None
        return True
