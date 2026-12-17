"""Session mode: record the game session with OBS, cut its clips once the game has exited.

    GameWatcher ── started ──► ObsLauncher (hidden OBS) ──► StartRecord
    GameWatcher ── exited ───► StopRecord ──► SessionProcessor: process_recording, prune,
                                              (delete the recording) ──► OBS closed later

* `GameWatcher` debounces the game process: the launcher hands over to the game, and the
  game must stay gone a while before the session ends.
* `SessionRecorder` only stops a recording it started: if OBS was already recording (the user
  pressed the button), that recording is theirs.
* OBS is closed `obs.process.close_delay_s` after the game exits, and only if the clipper
  started it; a game started again meanwhile keeps it.
* If OBS dies mid-session, the newest file in its record folder that grew during the session
  is taken as the recording (cut-off files are processed too), and while the game still runs,
  recording is started again.
* Processing runs on its own thread, one recording at a time, so a new game can be recorded
  while the last one is being cut. By default it waits until the game has exited: the scan
  would take the GPU and CPU from the next match (`session.process_during_game`).
"""

from __future__ import annotations

import logging
import queue
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

from finals_clipper import notify
from finals_clipper.builtin_capture import BuiltinRecorder
from finals_clipper.detectors.match_hud import MatchHud
from finals_clipper.detectors.player_state import DeathBar
from finals_clipper.encode import EncodePass, encode_pending
from finals_clipper.game import find_processes
from finals_clipper.input_log import InputRecorder
from finals_clipper.live_clip import LiveClipper
from finals_clipper.obs import ObsAuthError, ObsClient, ObsError, ObsRequestError, game_frame
from finals_clipper.obs_launcher import ObsLauncher, ObsLaunchError
from finals_clipper.process import GB, process_recording, prune
from finals_clipper.review.library import save_scan
from finals_clipper.storage import VIDEO_SUFFIXES, Recording, prune_recordings

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy as np

    from finals_clipper.config import AppConfig, ObsConfig
    from finals_clipper.process import ProcessResult

log = logging.getLogger(__name__)

RETRY_S = 30.0  # retry a failed start of recording this often while the game runs
HEALTH_S = 10.0  # check that OBS is still recording this often
# OBS not answering this many health checks in a row (while its process lives) is a lost
# recording; fewer is a busy OBS (a slow answer, a dropped connection) and is asked again.
HEALTH_TRIES = 3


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


def encode_between_matches(config: AppConfig) -> bool:
    """Clips re-encoded in the game's menus. Not with the built-in recording: its clips are
    compact as cut and re-encoded only to lay their keys on, which waits for the game's exit."""
    return config.clip.encode.between_matches and config.session.recorder != "builtin"


def game_probe(names: tuple[str, ...]) -> Callable[[], bool]:
    return lambda: bool(find_processes(names))


# --- OBS -----------------------------------------------------------------------------------


def newest_recording(folder: Path, since: float) -> Path | None:
    """The video in `folder` last written at or after `since` (epoch seconds)."""
    best: tuple[float, Path] | None = None
    try:
        if not folder.is_dir():
            return None
        for p in folder.iterdir():
            if p.suffix.lower() not in VIDEO_SUFFIXES:
                continue
            try:
                if not p.is_file():
                    continue
                mtime = p.stat().st_mtime
            except OSError:  # gone meanwhile
                continue
            if mtime >= since and (best is None or mtime > best[0]):
                best = (mtime, p)
    except OSError as exc:  # the folder's drive went away
        log.warning("cannot look into %s: %s", folder, exc)
        return None
    return best[1] if best else None


class SessionRecorder:
    """Starts and stops the session recording in OBS, launching OBS first if needed.

    With `replay=True` (live mode) it runs OBS's replay buffer instead of a recording, and
    `save_replay` writes the buffer to a file. Thread-safe: the live clipper saves from its
    own thread while the session loop looks at the game.
    """

    def __init__(
        self,
        config: ObsConfig,
        launcher: ObsLauncher,
        *,
        replay: bool = False,
        client: Callable[[ObsConfig], ObsClient] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.launcher = launcher
        self._make_client = client or (
            lambda c: ObsClient(c.host, c.port, c.password(), timeout_s=3.0)
        )
        self._clock, self._wall, self._sleep = clock, wall, sleep
        self._client: ObsClient | None = None
        self.replay = replay
        self._status, self._start, self._stop = (
            ("GetReplayBufferStatus", "StartReplayBuffer", "StopReplayBuffer")
            if replay
            else ("GetRecordStatus", "StartRecord", "StopRecord")
        )
        self._lock = threading.RLock()
        self.recording = False  # a recording this recorder started is running
        self.started_at: float | None = None  # wall time it started
        self.record_dir: Path | None = None
        self.foreign = False  # OBS was already recording when the session began

    def _connect(self, wait_s: float) -> ObsClient:
        """A client with a working connection, retrying while OBS starts up."""
        with self._lock:
            return self._connect_locked(wait_s)

    def _connect_locked(self, wait_s: float) -> ObsClient:
        if self._client is None:
            self._client = self._make_client(self.config)
        deadline = self._clock() + wait_s
        while True:
            try:
                self._client.request("GetVersion")
                return self._client
            except ObsError as exc:
                if self._clock() >= deadline or isinstance(exc, ObsAuthError):
                    raise
                self._sleep(1.0)

    def prepare(self) -> ObsClient:
        """Make sure OBS runs and answers; ObsError / ObsLaunchError if it cannot."""
        with self._lock:
            return self._prepare()

    def _prepare(self) -> ObsClient:
        launched = self.launcher.ensure_running() if self.config.process.manage else False
        client = self._connect(self.config.process.startup_timeout_s if launched else 5.0)
        try:
            folder = client.request("GetRecordDirectory").get("recordDirectory")
            self.record_dir = Path(folder) if folder else None
        except ObsError:
            self.record_dir = None
        return client

    def frame(self, width: int) -> np.ndarray | None:
        """The game as OBS captures it; None while OBS has no picture of it. ObsError if gone."""
        with self._lock:
            return game_frame(self._connect(0.0), width)

    def start(self) -> None:
        """Make sure OBS runs and records (or buffers); ObsError / ObsLaunchError if not."""
        with self._lock:
            client = self._prepare()
            what = "replay buffer" if self.replay else "recording"
            if client.request(self._status).get("outputActive"):
                if not self.recording and self.started_at is not None and self.launcher.owns():
                    # The OBS we started, where we started an output before: it is ours (a
                    # health check gave up on it). Take it back rather than disown it.
                    self.recording, self.foreign = True, False
                    log.info("OBS's %s runs: taken back as ours", what)
                    return
                self.foreign = not self.recording
                if self.foreign:
                    log.info("OBS's %s already runs: it is left to the user", what)
                return
            started = self._wall()  # before the request: OBS creates the file while answering
            client.request(self._start)
            self.recording, self.foreign = True, False
            self.started_at = started
            log.info("%s started", what)

    def is_recording(self) -> bool:
        with self._lock:
            client = self._connect(0.0)
            return bool(client.request(self._status).get("outputActive"))

    def stop(self) -> Path | None:
        """Stop the recording this recorder started; returns the file (None: nothing of ours,
        or the replay buffer, which leaves no file of its own)."""
        with self._lock:
            if not self.recording:
                self.foreign = False
                return None
            self.recording = False
            path = None
            for attempt in (1, 2):  # a busy OBS: once more on a new connection
                try:
                    path = self._connect(5.0).request(self._stop).get("outputPath")
                    break
                except ObsError as exc:
                    log.warning("could not stop the %s (%s), try %d", self._stop, exc, attempt)
                    self._drop_locked()
            if self.replay:
                log.info("replay buffer stopped")
                return None
            found = Path(path) if path else self.lost_recording()
            log.info("recording stopped: %s", found)
            return found

    def lost_recording(self) -> Path | None:
        """The file of a recording OBS stopped writing on its own (e.g. it crashed)."""
        if self.replay or self.record_dir is None or self.started_at is None:
            return None
        return newest_recording(self.record_dir, self.started_at - 2.0)

    def save_replay(self, timeout_s: float = 20.0) -> Path:
        """Write the replay buffer to a file and return it once written. ObsError if not."""
        with self._lock:
            client = self._connect(5.0)
            before = self._last_replay(client)
            client.request("SaveReplayBuffer")
        deadline = self._clock() + timeout_s
        while True:
            self._sleep(0.25)
            with self._lock:
                path = self._last_replay(self._connect(5.0))
            if path is not None and path != before:
                saved = Path(path)
                wait_until_written(
                    saved, settle_s=0.5, timeout_s=timeout_s, sleep=self._sleep, clock=self._clock
                )
                return saved
            if self._clock() >= deadline:
                raise ObsError("OBS did not save the replay buffer")

    def last_replay(self) -> Path | None:
        """The file OBS saved its replay buffer to last (by us or by its hotkey). ObsError."""
        with self._lock:
            path = self._last_replay(self._connect(2.0))
        return Path(path) if path else None

    @staticmethod
    def _last_replay(client: ObsClient) -> str | None:
        try:
            path = client.request("GetLastReplayBufferReplay").get("savedReplayPath")
        except ObsRequestError:  # none saved yet in this OBS run
            return None
        return str(path) if path else None

    def drop(self) -> None:
        """Forget the connection (OBS went away)."""
        with self._lock:
            self._drop_locked()

    def _drop_locked(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


# --- processing ----------------------------------------------------------------------------


@dataclass(slots=True)
class ProcessedSession:
    recording: str
    finished_at: str
    clips: int = 0
    kept: int = 0  # already cut by an earlier run
    events: int = 0
    pruned: int = 0
    deleted: bool = False
    old_recordings: int = 0  # older session recordings deleted (`storage.py`)
    error: str | None = None


@dataclass(slots=True)
class _Progress:
    recording: str = ""
    stage: str = ""
    share: float = 0.0


def wait_until_written(
    path: Path,
    *,
    settle_s: float = 2.0,
    timeout_s: float = 60.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Return once the file has stopped growing (OBS may still be finishing it); TimeoutError
    if it still grows after `timeout_s` (something still writes it: not ready to cut)."""
    deadline = clock() + timeout_s
    last = -1
    while clock() < deadline:
        size = path.stat().st_size if path.exists() else -1
        if size == last and size > 0:
            return
        last = size
        sleep(settle_s)
    raise TimeoutError(f"{path.name} is still being written")


class SessionProcessor:
    """Cuts clips from finished session recordings on a background thread, one at a time."""

    def __init__(
        self,
        config: Callable[[], AppConfig],
        *,
        output_dir: Path | None = None,
        process: Callable[..., ProcessResult] = process_recording,
        save_scan: Callable[..., object] = save_scan,
        settle: Callable[[Path], None] = wait_until_written,
        now: Callable[[], datetime] = datetime.now,
        hold: Callable[[], bool] = lambda: False,
        hold_poll_s: float = 5.0,
        game: Callable[[], bool] = lambda: False,
        encode: Callable[..., EncodePass | None] = encode_pending,
    ) -> None:
        self._config = config
        self._output_dir = output_dir
        # While hold() is true (the game runs), recordings wait in the queue.
        self._hold = hold
        self._hold_poll_s = hold_poll_s
        self._holding = False
        # Re-encoding clips only while `game()` is false (the game closed, or between matches),
        # whatever `hold` says.
        self._game = game
        self._encode = encode
        self._encode_queued = False
        self.encoded = EncodePass()  # every pass since the app started
        self._process = process
        self._save_scan = save_scan
        self._settle = settle
        self._now = now
        self._queue: queue.Queue[Path | None] = queue.Queue()  # None: re-encode clips
        self._lock = threading.Lock()
        self._busy = _Progress()
        self._pending: list[str] = []
        self.history: list[ProcessedSession] = []  # newest last
        self._thread: threading.Thread | None = None

    @property
    def output_dir(self) -> Path | None:
        """The clips' folder when not the config's."""
        return self._output_dir

    def submit(self, path: Path) -> None:
        with self._lock:
            self._pending.append(path.name)
            self._ensure_thread()
        self._queue.put(path)

    def encode_while(self, busy: Callable[[], bool]) -> None:
        """What keeps clips from being re-encoded (instead of the `game` given)."""
        self._game = busy

    def submit_encode(self) -> None:
        """Re-encode the clips not re-encoded yet, after what is queued; skipped in a game."""
        with self._lock:
            if self._encode_queued:
                return
            self._encode_queued = True
            self._ensure_thread()
        self._queue.put(None)

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._work, name="session-processor", daemon=True
            )
            self._thread.start()

    def wait(self, timeout: float = 60.0) -> None:
        """Block until every submitted recording is done (tests, the CLI on exit)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._pending and not self._busy.recording and not self._encode_queued:
                    return
            time.sleep(0.05)
        raise TimeoutError("session processing did not finish")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "busy": {
                    "recording": self._busy.recording,
                    "stage": self._busy.stage,
                    "share": round(self._busy.share, 3),
                }
                if self._busy.recording
                else None,
                "queued": list(self._pending),
                "waiting_for_game": self._holding,
                "history": [_session_payload(s) for s in self.history[-5:]],
                "encoded": {
                    "clips": self.encoded.encoded,
                    "failed": self.encoded.failed,
                    "freed_gb": round(self.encoded.saved_bytes / GB, 1),
                },
            }

    def _work(self) -> None:
        while True:
            path = self._queue.get()
            if path is None:
                self._encode_clips()
                continue
            while self._hold():
                with self._lock:
                    self._holding = True
                time.sleep(self._hold_poll_s)
            with self._lock:
                self._holding = False
                if path.name in self._pending:
                    self._pending.remove(path.name)
                self._busy = _Progress(path.name, "wait")
            try:
                result = self.run(path)
            except Exception as exc:  # reported on the page; the worker must survive
                log.exception("processing %s failed", path)
                result = ProcessedSession(
                    path.name, self._now().isoformat(timespec="seconds"), error=str(exc)
                )
            with self._lock:
                self.history.append(result)
                self._busy = _Progress()

    def _encode_clips(self) -> None:
        config = self._config()
        try:
            if self._game():
                return  # a match's end or the game's exit queues another pass
            with self._lock:
                self._busy = _Progress("клипы", "сжатие")
            result = self._encode(
                self._output_dir or config.clip.output_dir,
                config.clip.encode,
                stop=self._game,
                progress=lambda i, n: self._report("сжатие", i, n),
                keys_position=config.clip.keys_burn_position(),
                skip_compact=config.session.recorder == "builtin",
            )
            if result is not None:
                with self._lock:
                    self.encoded.add(result)
        except Exception:  # the worker must survive
            log.exception("encoding clips failed")
        finally:
            with self._lock:
                self._encode_queued = False
                self._busy = _Progress()

    def _report(self, stage: str, done: float, total: float) -> None:
        with self._lock:
            self._busy.stage = stage
            self._busy.share = done / total if total > 0 else 0.0

    def _keep_scan(self, path: Path, info: Any, tracks: Any, fps: float, config: AppConfig) -> None:
        """Save the pass as the recording's review scan: no second scan to check its moments."""
        try:
            self._save_scan(path, info, tracks, config, fps=fps)
        except Exception:  # the clips matter more: cut them anyway
            log.exception("could not save the scan of %s for review", path)

    def run(self, path: Path) -> ProcessedSession:
        config = self._config()
        self._settle(path)
        out = self._output_dir or config.clip.output_dir
        result = self._process(
            path,
            config,
            output_dir=out,
            hwaccel=config.review.hwaccel,
            progress=self._report,
            on_scored=lambda info, tracks, fps: self._keep_scan(path, info, tracks, fps, config),
        )
        done = ProcessedSession(path.name, self._now().isoformat(timespec="seconds"))
        done.events = len(result.events)
        done.clips = sum(1 for c in result.clips if c.path is not None and not c.skipped)
        done.kept = sum(1 for c in result.clips if c.skipped)
        done.pruned = len(
            prune(
                out,
                keep_min_score=config.scoring.keep_min_score,
                keep_low_days=config.scoring.keep_low_days,
                max_total_bytes=round(config.scoring.keep_max_gb * GB),
                now=self._now(),
            )
        )
        if config.session.delete_source:
            path.unlink(missing_ok=True)
            done.deleted = True
        done.old_recordings = len(clean_up_recordings(config, self._now()))
        log.info(
            "%s: %d events, %d clips cut, %d already there, %d old clips pruned%s%s",
            path.name,
            done.events,
            done.clips,
            done.kept,
            done.pruned,
            ", recording deleted" if done.deleted else "",
            f", {done.old_recordings} old recordings deleted" if done.old_recordings else "",
        )
        self.submit_encode()
        return done


def clean_up_recordings(config: AppConfig, now: datetime) -> list[Recording]:
    """Delete the old recordings `storage` says to; logged one by one."""
    st = config.storage
    gone = prune_recordings(
        config.review.recordings_dirs,
        list(config.detection),
        keep_days=st.keep_days,
        max_gb=st.max_gb,
        now=now,
    )
    for r in gone:
        log.info("old recording deleted: %s (%.1f GB)", r.path, r.size / GB)
    return gone


def _session_payload(s: ProcessedSession) -> dict[str, Any]:
    return {
        "recording": s.recording,
        "finished_at": s.finished_at,
        "clips": s.clips,
        "kept": s.kept,
        "events": s.events,
        "pruned": s.pruned,
        "old_recordings": s.old_recordings,
        "deleted": s.deleted,
        "error": s.error,
    }


# --- the loop ------------------------------------------------------------------------------


@dataclass(slots=True)
class _State:
    phase: str = "idle"  # idle | starting | waiting (for a match) | recording | error
    view: str = ""  # what the last look at the game showed (match mode)
    error: str | None = None
    retry_at: float | None = None
    close_at: float | None = None
    checked_at: float = 0.0
    log: list[str] = field(default_factory=list)


class SessionRunner:
    """The session loop: call `step` every couple of seconds, or `run` it on a thread."""

    def __init__(
        self,
        config: AppConfig,
        *,
        watcher: GameWatcher,
        recorder: SessionRecorder | BuiltinRecorder,
        processor: SessionProcessor,
        hud: MatchHud | None = None,
        dead: Callable[[Any], bool] | None = None,
        clipper: LiveClipper | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
    ) -> None:
        self.config = config
        self.watcher = watcher
        self.recorder = recorder
        self.processor = processor
        # With a HUD detector, record matches only: OBS waits from game start, and the
        # recording follows the match HUD (`session.match_only`).
        self.hud = hud
        # The death bar keeps a recorded match going while the HUD is away: dead, spectating,
        # team wiped (up to 80 s). It never starts one: the red tournament bracket looks
        # like the bar now and then.
        self.dead = dead
        # Live mode: the recorder runs the replay buffer, and this saves clips from it while
        # a match is on (armed when the buffer starts, flushed before it stops).
        self.clipper = clipper
        s = config.session
        self.match = GameWatcher(
            self._in_match, start_after_s=s.match_start_s, stop_after_s=s.match_end_s, clock=clock
        )
        self._clock, self._wall = clock, wall
        self._free = free_bytes
        # Called before OBS is closed: other connections to OBS must let go first (an open
        # idle one keeps OBS from finishing its shutdown).
        self.before_obs_close: Callable[[], None] | None = None
        self._state = _State()
        self._obs_misses = 0  # health checks in a row OBS did not answer
        # Who captures, in the page's notes: OBS, or the built-in capture.
        self._who = "Захват" if isinstance(recorder, BuiltinRecorder) else "OBS"
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @classmethod
    def from_config(cls, config: AppConfig, *, output_dir: Path | None = None) -> SessionRunner:
        s = config.session
        live = s.mode == "live"
        recorder: SessionRecorder | BuiltinRecorder
        if s.recorder == "builtin":
            from finals_clipper.input_log import game_in_front

            clips = output_dir or config.clip.output_dir
            recorder = BuiltinRecorder(
                config,
                folder=config.builtin.folder or clips / ".buffer",
                in_front=game_in_front(config.game.process_names),
            )
        else:
            recorder = SessionRecorder(config.obs, ObsLauncher(config.obs.process), replay=live)
        probe = game_probe(config.game.process_names)
        watcher = GameWatcher(
            probe,
            start_after_s=s.start_after_s,
            stop_after_s=s.stop_after_s,
        )
        processor = SessionProcessor(
            lambda: config,
            output_dir=output_dir,
            hold=(lambda: False) if s.process_during_game else (lambda: watcher.running),
            # The process itself too: the watcher calls a game running only after a while.
            game=lambda: watcher.running or probe(),
        )
        runner = cls(
            config,
            watcher=watcher,
            recorder=recorder,
            processor=processor,
            hud=MatchHud.from_file(s.match_template, s.match_threshold) if s.match_only else None,
            dead=DeathBar.from_config(config.player_state).is_dead,
            clipper=(
                LiveClipper(
                    config,
                    recorder,
                    output_dir=output_dir,
                    dry_run=s.dry_run,
                    left_list=s.log_file.with_name("left-buffers.txt"),
                    cut_after_match=s.cut_after_match,
                    inputs=(
                        InputRecorder.for_game(config.game.process_names)
                        if config.clip.keys
                        else None
                    ),
                )
                if live
                else None
            ),
        )
        if s.match_only and encode_between_matches(config):
            game = processor._game
            processor.encode_while(lambda: game() and runner.in_match())
        return runner

    def in_match(self) -> bool:
        """A match is on, or about to be (OBS starting, the buffer or a recording running).

        Out of one, in the game's menus, clips may be re-encoded: the GPU is the game's
        and OBS's again once a match starts.
        """
        return self._state.phase in ("starting", "recording")

    # --- thread -------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self.run, name="session", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stop the loop and a recording in progress; OBS is left as it is.

        The recording is not processed: the app is closing. Its clips can be cut later from
        the recordings page or with `finals-clipper process`.
        """
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        if self.clipper is not None:
            self.clipper.disarm()  # what waits is saved while the buffer still runs
        if self.recorder.recording:
            try:
                path = self.recorder.stop()
            except ObsError as exc:
                log.warning("could not stop the recording on exit: %s", exc)
            else:
                log.info("app closing: recording stopped, not processed: %s", path)

    def run(self, interval_s: float = 2.0) -> None:
        log.info("session mode on: waiting for the game")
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
        now = self._clock()
        st = self._state
        if change == "started":
            self._note("игра запущена")
            st.close_at = None
            self._begin()
        elif change == "exited":
            self._note("игра закрыта")
            try:
                self._finish_recording()
            finally:  # whatever happened to the last recording, the session goes idle
                self.processor.submit_encode()  # clips cut in the game (live mode), any left
                self.match.reset()
                with self._lock:
                    st.phase, st.error, st.retry_at, st.view = "idle", None, None, ""
                if self.recorder.launcher.owns():
                    # OBS waits a while (the game may be back); the capture has no window left.
                    builtin = isinstance(self.recorder, BuiltinRecorder)
                    st.close_at = now + (0.0 if builtin else self.config.obs.process.close_delay_s)
        elif self.watcher.running:
            if st.retry_at is not None and now >= st.retry_at:
                self._begin()
            elif self.hud is not None and st.phase in ("waiting", "recording"):
                self._follow_match()
            elif self.recorder.recording and now - st.checked_at >= HEALTH_S:
                self._check_health()
        elif st.close_at is not None and now >= st.close_at:
            st.close_at = None
            if self.before_obs_close is not None:
                self.before_obs_close()
            self.recorder.drop()
            if self.recorder.launcher.close():
                self._note(f"{self._who} закрыт")

    def _begin(self) -> None:
        with self._lock:
            self._state.phase = "starting"
        if self.hud is not None:
            self._wait_for_match()
            return
        self._record()

    def _wait_for_match(self) -> None:
        try:
            self.recorder.prepare()
        except (ObsError, ObsLaunchError) as exc:
            self._failed(f"{self._who} не готов: {exc}")
            return
        self.match.reset()
        with self._lock:
            self._state.phase = "waiting"
            self._state.error, self._state.retry_at = None, None

    def _in_match(self) -> bool:
        assert self.hud is not None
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
            view = "не в матче" if frame is not None else f"{self._who} не видит игру"
        with self._lock:
            self._state.view = view
        return seen or dead

    def _follow_match(self) -> None:
        try:
            change = self.match.poll()
        except ObsError as exc:
            if self.recorder.recording:
                self._check_health()  # processes what was recorded, then starts over
            else:
                self.recorder.drop()
                self._failed(f"{self._who} не отвечает: {exc}")
            return
        if change == "started":
            self._note("матч начался")
            self._record()
        elif change == "exited":
            self._note("матч закончился")
            try:
                self._finish_recording()
            finally:
                with self._lock:
                    self._state.phase = "waiting"
                if encode_between_matches(self.config):
                    self.processor.submit_encode()  # in the menus, till the next match
        elif self.recorder.recording and self._clock() - self._state.checked_at >= HEALTH_S:
            self._check_health()

    def _failed(self, problem: str) -> None:
        log.warning("%s", problem)
        with self._lock:
            self._state.phase, self._state.error = "error", problem
            self._state.retry_at = self._clock() + RETRY_S

    def _record(self) -> None:
        try:
            self.recorder.start()
        except (ObsError, ObsLaunchError) as exc:
            log.warning("could not start recording: %s", exc)
            self.recorder.drop()
            with self._lock:
                self._state.phase, self._state.error = "error", str(exc)
                self._state.retry_at = self._clock() + RETRY_S
            return
        with self._lock:
            self._state.phase = "recording"
            self._state.error, self._state.retry_at = None, None
            self._state.checked_at = self._clock()
        if self.recorder.recording:
            if self.clipper is not None:
                self.clipper.arm()
            self._note("буфер повтора включён" if self.recorder.replay else "запись началась")
        self._check_space()

    def _check_health(self) -> None:
        self._state.checked_at = self._clock()
        try:
            if self.recorder.is_recording():
                self._obs_misses = 0
                return
            problem = f"{self._who} перестал писать"
        except ObsError as exc:
            self._obs_misses += 1
            alive = self.recorder.launcher.running()
            if alive and self._obs_misses < HEALTH_TRIES:
                log.warning(
                    "OBS did not answer (%s), %d of %d: asked again on a new connection",
                    exc, self._obs_misses, HEALTH_TRIES,
                )  # fmt: skip
                self.recorder.drop()
                return
            problem = f"{self._who} не отвечает: {exc}"
        self._obs_misses = 0
        log.warning("%s; the recording so far is processed, recording starts again", problem)
        self._note(problem)
        if self.clipper is not None:
            self.clipper.disarm(flush=False)  # the buffer is gone with it
        lost = self.recorder.lost_recording()
        self.recorder.recording = False
        self.recorder.drop()
        if lost is not None and self.config.session.process:
            self.processor.submit(lost)
        with self._lock:
            self._state.phase, self._state.error = "error", problem
            self._state.retry_at = self._clock()  # start again on the next step

    def _finish_recording(self) -> None:
        if self.clipper is not None:
            self.clipper.disarm()  # save what waits while the buffer still runs
        path = self.recorder.stop()
        if self.clipper is not None:  # a save of the last seconds, written after the stop
            self.clipper.after_stop(self.recorder.record_dir)
        if path is None:
            return
        self._note(f"записано: {path.name}")
        if self.config.session.process:
            self.processor.submit(path)

    def _check_space(self) -> None:
        """Warn when OBS's folder or the clips' drive runs low (a match start)."""
        clips = self.processor.output_dir or self.config.clip.output_dir
        folders = [self.recorder.record_dir, clips]
        seen: set[str] = set()
        for folder in folders:
            if folder is None:
                continue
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
                        f"{free_gb:.0f} ГБ свободно на {probe.anchor or folder}: "
                        "клипы до сжатия занимают ~250 МБ каждый",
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
                "foreign": self.recorder.foreign,
                "match_only": self.hud is not None,
                "view": st.view,
                "obs_ours": self.recorder.launcher.launched is not None,
                "closing_in_s": (
                    max(0.0, st.close_at - self._clock()) if st.close_at is not None else None
                ),
                "log": list(st.log),
            }
        data["processing"] = self.processor.snapshot()
        data["live"] = self.clipper.snapshot() if self.clipper is not None else None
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
