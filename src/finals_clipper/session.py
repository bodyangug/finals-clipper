"""The session: wait for the game, keep the buffer during its matches, clip, tidy up.

    GameWatcher ── started ──► GameRecorder: the capture runs
    match HUD ──── seen ─────► the buffer is kept, LiveClipper takes events
              ──── gone ─────► the match's clips are cut
    GameWatcher ── exited ───► the capture stops; ClipWorker prunes and re-encodes clips

* `GameWatcher` debounces the game process: the launcher hands over to the game, and the
  game must stay gone a while before the session ends.
* A match starts with its HUD and goes on while the HUD or the death bar is on screen.
* If the capture stops mid-match (the game changed its window, a driver reset), it is
  started again while the game runs.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

from finals_clipper import notify
from finals_clipper.clip_files import GB, prune
from finals_clipper.detectors.match_hud import MatchHud
from finals_clipper.detectors.player_state import DeathBar
from finals_clipper.encode import EncodePass, encode_pending
from finals_clipper.game import find_processes
from finals_clipper.input_log import InputRecorder, game_in_front
from finals_clipper.live_clip import LiveClipper
from finals_clipper.recorder import CaptureError, GameRecorder

if TYPE_CHECKING:
    from collections.abc import Callable

    from finals_clipper.config import AppConfig

log = logging.getLogger(__name__)

RETRY_S = 30.0  # retry a failed start of the capture this often while the game runs
HEALTH_S = 10.0  # check that the capture still runs this often


# --- the game ------------------------------------------------------------------------------


class GameWatcher:
    """Turns "is a game process there" polls into debounced `started` / `exited` changes."""

    def __init__(
        self,
        is_running: Callable[[], bool],
        *,
        start_after_s: float,
        stop_after_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._is_running = is_running
        self.start_after_s = start_after_s
        self.stop_after_s = stop_after_s
        self._clock = clock
        self.running = False
        self._since: float | None = None  # when the raw state began to differ

    def poll(self) -> str | None:
        seen, now = self._is_running(), self._clock()
        if seen == self.running:
            self._since = None
            return None
        if self._since is None:
            self._since = now
        wait = self.start_after_s if seen else self.stop_after_s
        if now - self._since < wait:
            return None
        self.running, self._since = seen, None
        return "started" if seen else "exited"

    def reset(self) -> None:
        """Forget what was seen: the next `started` needs a fresh `start_after_s`."""
        self.running, self._since = False, None


def game_probe(names: tuple[str, ...]) -> Callable[[], bool]:
    return lambda: bool(find_processes(names))


# --- the clips on disk ---------------------------------------------------------------------


class ClipWorker:
    """Prunes and re-encodes the clips on a background thread, only while no game runs."""

    def __init__(
        self,
        config: AppConfig,
        *,
        output_dir: Path | None = None,
        game: Callable[[], bool] = lambda: False,
        now: Callable[[], datetime] = datetime.now,
        encode: Callable[..., EncodePass | None] = encode_pending,
    ) -> None:
        self._config = config
        self.output_dir = output_dir or config.clip.output_dir
        self._game = game
        self._now = now
        self._encode = encode
        self.encoded = EncodePass()  # every pass since the app started
        self._lock = threading.Lock()
        self._share: float | None = None  # of the pass going on; None: none is
        self._wanted = False  # a pass was asked for and has not begun
        self._thread: threading.Thread | None = None

    def submit(self) -> None:
        """Ask for a pass (after the one under way); a game's start ends it between clips."""
        with self._lock:
            self._wanted = True
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name="clip-worker", daemon=True)
                self._thread.start()

    def wait(self, timeout: float = 60.0) -> None:
        """Block until every pass asked for is done (tests)."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "encoding": None if self._share is None else round(self._share, 3),
                "clips": self.encoded.encoded,
                "failed": self.encoded.failed,
                "freed_gb": round(self.encoded.saved_bytes / GB, 1),
            }

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._wanted:
                    self._thread = None
                    return
                self._wanted = False
            if not self._game():  # else the game's exit asks for another pass
                self._pass()

    def _pass(self) -> None:
        try:
            self._prune()
            self._compress()
        except Exception:  # the worker must survive
            log.exception("tidying the clips failed")
        finally:
            with self._lock:
                self._share = None

    def _prune(self) -> None:
        scoring = self._config.scoring
        gone = prune(
            self.output_dir,
            keep_min_score=scoring.keep_min_score,
            keep_low_days=scoring.keep_low_days,
            max_total_bytes=round(scoring.keep_max_gb * GB),
            now=self._now(),
        )
        if gone:
            log.info("%d old clips deleted", len(gone))

    def _compress(self) -> None:
        clip = self._config.clip
        self._report(0, 1)
        done = self._encode(
            self.output_dir,
            clip.encode,
            stop=self._game,
            progress=self._report,
            keys_position=clip.keys_burn_position(),
        )
        if done is not None:
            with self._lock:
                self.encoded.add(done)

    def _report(self, done: int, total: int) -> None:
        with self._lock:
            self._share = done / total if total > 0 else 0.0


# --- the loop ------------------------------------------------------------------------------


@dataclass(slots=True)
class _State:
    phase: str = "idle"  # idle | starting | waiting (for a match) | recording | error
    view: str = ""  # what the last look at the game showed
    error: str | None = None
    retry_at: float | None = None
    checked_at: float = 0.0
    log: list[str] = field(default_factory=list)


class SessionRunner:
    """The session loop: call `step` every couple of seconds, or `run` it on a thread."""

    def __init__(
        self,
        config: AppConfig,
        *,
        watcher: GameWatcher,
        recorder: GameRecorder,
        clipper: LiveClipper,
        clips: ClipWorker,
        hud: MatchHud,
        dead: Callable[[Any], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
    ) -> None:
        self.config = config
        self.watcher = watcher
        self.recorder = recorder
        self.clipper = clipper  # armed when a match starts, flushed when it ends
        self.clips = clips
        self.hud = hud
        # The death bar keeps a match going while the HUD is away: dead, spectating, team
        # wiped (up to 80 s). It never starts one: the red tournament bracket looks like
        # the bar now and then.
        self.dead = dead
        s = config.session
        self.match = GameWatcher(
            self._in_match, start_after_s=s.match_start_s, stop_after_s=s.match_end_s, clock=clock
        )
        self._clock, self._wall = clock, wall
        self._free = free_bytes
        self._state = _State()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @classmethod
    def from_config(cls, config: AppConfig, *, output_dir: Path | None = None) -> SessionRunner:
        s, names = config.session, config.game.process_names
        clips_dir = output_dir or config.clip.output_dir
        recorder = GameRecorder(
            config,
            folder=config.recording.folder or clips_dir / ".buffer",
            in_front=game_in_front(names),
        )
        probe = game_probe(names)
        watcher = GameWatcher(probe, start_after_s=s.start_after_s, stop_after_s=s.stop_after_s)
        return cls(
            config,
            watcher=watcher,
            recorder=recorder,
            clipper=LiveClipper(
                config,
                recorder,
                output_dir=output_dir,
                dry_run=s.dry_run,
                left_list=s.log_file.with_name("left-buffers.txt"),
                cut_after_match=s.cut_after_match,
                inputs=InputRecorder.for_game(names) if config.clip.keys else None,
            ),
            # The process itself too: the watcher calls a game running only after a while.
            clips=ClipWorker(
                config, output_dir=output_dir, game=lambda: watcher.running or probe()
            ),
            hud=MatchHud.from_file(s.match_template, s.match_threshold),
            dead=DeathBar.from_config(config.player_state).is_dead,
        )

    # --- thread -------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self.run, name="session", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """The app closes: stop the loop, cut the clips that wait and end the capture."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._end_match()
        self.recorder.close()

    def run(self, interval_s: float = 2.0) -> None:
        log.info("session on: waiting for the game")
        failing: str | None = None  # the step's error while it keeps failing the same way
        repeats = 0
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as exc:  # a bug must not end the session loop
                failing, repeats = self._log_failure(exc, failing, repeats)
            else:
                if repeats:
                    log.info("session step works again (failed %d times more)", repeats)
                failing, repeats = None, 0
            self._stop.wait(interval_s)

    @staticmethod
    def _log_failure(exc: Exception, failing: str | None, repeats: int) -> tuple[str, int]:
        """The traceback once; the same error again (every step, for an hour of a match) is
        one short line now and then, so the log does not fill up with copies of it."""
        what = f"{type(exc).__name__}: {exc}"
        if what != failing:
            log.exception("session step failed")
            return what, 0
        repeats += 1
        if repeats in (1, 10) or repeats % 100 == 0:
            log.error("session step failed again (%d): %s", repeats, what)
        return what, repeats

    # --- one step -----------------------------------------------------------------------

    def step(self) -> None:
        change = self.watcher.poll()
        st = self._state
        if change == "started":
            self._note("игра запущена")
            self._begin()
        elif change == "exited":
            self._note("игра закрыта")
            try:
                self._end_match()
            finally:  # whatever happened to the last match, the session goes idle
                self.match.reset()
                with self._lock:
                    st.phase, st.error, st.retry_at, st.view = "idle", None, None, ""
                if self.recorder.close():
                    self._note("захват закрыт")
                self.clips.submit()
        elif self.watcher.running:
            if st.retry_at is not None:
                if self._clock() >= st.retry_at:
                    self._begin()
            elif st.phase in ("waiting", "recording"):
                self._follow_match()

    def _begin(self) -> None:
        """The game runs: start the capture and look for a match."""
        with self._lock:
            self._state.phase = "starting"
        try:
            self.recorder.prepare()
        except CaptureError as exc:
            self._failed(f"захват не готов: {exc}")
            return
        self.match.reset()
        with self._lock:
            self._state.phase = "waiting"
            self._state.error, self._state.retry_at = None, None

    def _in_match(self) -> bool:
        frame = self.recorder.frame(self.hud.frame_width)
        seen = frame is not None and self.hud.in_match(frame)
        dead = (
            not seen
            and frame is not None
            and self.dead is not None
            and self._state.phase == "recording"
            and self.dead(frame)
        )
        if seen:
            view = "в матче"
        elif dead:
            view = "в матче, вы мертвы"
        else:
            view = "не в матче" if frame is not None else "захват не видит игру"
        with self._lock:
            self._state.view = view
        return seen or dead

    def _follow_match(self) -> None:
        try:
            change = self.match.poll()
        except CaptureError as exc:
            self._lost(exc)
            return
        if change == "started":
            self._note("матч начался")
            self._start_match()
        elif change == "exited":
            self._note("матч закончился")
            try:
                self._end_match()
            finally:
                with self._lock:
                    self._state.phase = "waiting"
        elif self.recorder.recording and self._clock() - self._state.checked_at >= HEALTH_S:
            self._check_health()

    def _failed(self, problem: str, *, retry_s: float = RETRY_S) -> None:
        log.warning("%s", problem)
        with self._lock:
            self._state.phase, self._state.error = "error", problem
            self._state.retry_at = self._clock() + retry_s

    def _start_match(self) -> None:
        try:
            self.recorder.start()
        except CaptureError as exc:
            self._failed(str(exc))
            return
        with self._lock:
            self._state.phase = "recording"
            self._state.checked_at = self._clock()
        self.clipper.arm()
        self._note("буфер повтора включён")
        self._check_space()

    def _check_health(self) -> None:
        self._state.checked_at = self._clock()
        try:
            self.recorder.is_recording()
        except CaptureError as exc:
            self._lost(exc)

    def _lost(self, exc: CaptureError) -> None:
        """The capture stopped while the game runs: start it again on the next step."""
        self._note(str(exc))
        self._end_match(flush=False)  # the buffer is gone with it
        self._failed(str(exc), retry_s=0.0)

    def _end_match(self, *, flush: bool = True) -> None:
        if not self.clipper.armed:
            return
        self.clipper.disarm(flush=flush)  # save what waits while the buffer still runs
        self.recorder.stop()
        self.clipper.after_stop(self.recorder.saved_dir)  # a save of the last seconds

    def _check_space(self) -> None:
        """Warn when the drives of the buffer or the clips run low (a match start)."""
        seen: set[str] = set()
        for folder in (self.recorder.folder, self.clips.output_dir):
            probe = folder if folder.exists() else Path(folder.anchor or folder)
            drive = probe.anchor.lower() or str(probe)
            if drive in seen or not probe.exists():
                continue
            seen.add(drive)
            try:
                free_gb = self._free(probe) / 1e9
            except OSError:
                continue
            if free_gb < self.config.session.min_free_gb:
                log.warning("only %.1f GB free on %s", free_gb, folder)
                self._note(f"мало места: {free_gb:.0f} ГБ свободно на {folder}")
                if self.config.session.notify:
                    notify.notify(
                        "Мало места на диске",
                        f"{free_gb:.0f} ГБ свободно на {probe.anchor or folder}",
                    )

    def _note(self, text: str) -> None:
        stamp = datetime.fromtimestamp(self._wall()).strftime("%H:%M:%S")
        with self._lock:
            self._state.log = [*self._state.log[-19:], f"{stamp} {text}"]

    # --- for the page -------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            st = self._state
            data: dict[str, Any] = {
                "phase": st.phase,
                "error": st.error,
                "game": self.watcher.running,
                "recording_s": (
                    self._wall() - self.recorder.started_at
                    if self.recorder.recording and self.recorder.started_at is not None
                    else None
                ),
                "view": st.view,
                "log": list(st.log),
            }
        data["tidy"] = self.clips.snapshot()
        data["live"] = self.clipper.snapshot()
        return data


def setup_logging(path: Path) -> None:
    """Log the app's own messages to a rotating file (and keep the console quiet)."""
    root = logging.getLogger("finals_clipper")
    if any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
