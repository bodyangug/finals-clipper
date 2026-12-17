"""State behind the status page (served by `web.py`).

Read-only: it reports checks, serves previews and plays existing clips. Nothing on the page
starts, stops or deletes anything; session mode, when on, runs beside it (`session.py`) and
the page only shows its state.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from finals_clipper.config import GameConfig, ObsConfig
from finals_clipper.game import GameState, find_game
from finals_clipper.obs import ObsMonitor
from finals_clipper.process import ClipSidecar
from finals_clipper.ui.status import (
    Check,
    Level,
    check_clips,
    check_config,
    check_game,
    check_obs,
    check_session,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from finals_clipper.builtin_capture import BuiltinRecorder
    from finals_clipper.config import AppConfig
    from finals_clipper.session import SessionRunner
    from finals_clipper.ui.live import LiveDetector

CLIP_TYPES = {".mp4": "video/mp4", ".mkv": "video/x-matroska"}


class NotFoundError(Exception):
    pass


class _Cached:
    """Re-run a check at most every `ttl_s` seconds; the page polls every second."""

    def __init__(self, ttl_s: float, fn: Callable[[], Any]) -> None:
        self._ttl, self._fn = ttl_s, fn
        self._at = -1e9
        self._value: Any = None
        self._lock = threading.Lock()

    def get(self) -> Any:
        with self._lock:
            now = time.monotonic()
            if now - self._at >= self._ttl:
                self._value, self._at = self._fn(), now
            return self._value

    def clear(self) -> None:
        with self._lock:
            self._at = -1e9


class StatusApp:
    def __init__(
        self,
        config_path: Path,
        live: LiveDetector | None = None,
        *,
        output_dir: Path | None = None,
        locate: Callable[[Sequence[str]], GameState] = find_game,
        obs: ObsMonitor | None = None,
        obs_probe: Callable[..., Check] = check_obs,
        session: SessionRunner | None = None,
    ) -> None:
        self._obs_probe = obs_probe
        self.session = session
        self.config_path = config_path
        self.live = live
        self._output_override = output_dir
        self._locate = locate
        self.obs = obs if obs is not None else ObsMonitor()
        self._config = _Cached(3.0, lambda: check_config(config_path))
        self._obs = _Cached(3.0, self._check_obs)
        self._clips = _Cached(5.0, self._check_clips)
        self._game = _Cached(2.0, self._check_game)
        self.quit = threading.Event()  # set: the app stops (a restart, or the tray's Quit)
        self.restart_requested = False
        self.port = 0  # the server's, once it listens: a restart asks for it again
        self.can_restart = False  # set by the app that knows how to start itself again

    # --- settings page ------------------------------------------------------------------

    def _password_env(self) -> str:
        config = self.config
        return config.obs.password_env if config else ObsConfig().password_env

    def settings_payload(self) -> dict[str, Any]:
        from finals_clipper import autostart, userenv
        from finals_clipper.settings import read_settings

        form = read_settings(self.config_path)
        name = self._password_env()
        form["obs_password"] = {"name": name, **userenv.describe(name)}
        form["autostart"] = autostart.is_enabled() if sys.platform == "win32" else None
        form["can_restart"] = self.can_restart
        form["developer"] = self.developer
        return form

    @property
    def developer(self) -> bool:
        """Developer mode: the pages show the developer's tools ([app] developer)."""
        config = self.config
        return bool(config and config.app.developer)

    def save_settings(self, changes: dict[str, Any]) -> None:
        from finals_clipper.settings import save_changes

        save_changes(self.config_path, changes)
        self._config.clear()
        self.apply_language()

    def save_config_text(self, text: str) -> None:
        from finals_clipper.settings import save_text

        save_text(self.config_path, text)
        self._config.clear()
        self.apply_language()

    def apply_language(self) -> None:
        """The config's language for the pages and notifications from now on."""
        from finals_clipper import i18n

        config = self.config
        i18n.set_language(config.app.language if config else "auto")

    def set_obs_password(self, password: str) -> dict[str, bool]:
        """Store the WebSocket password as a user variable; the page never gets it back."""
        from finals_clipper import userenv

        name = self._password_env()
        userenv.set_user_var(name, password)
        self._obs.clear()  # the monitor reconnects with it on the next poll
        return userenv.describe(name)

    def obs_setup_state(self) -> dict[str, Any]:
        """What OBS still lacks for the clipper (the settings page's "Настройка OBS")."""
        from finals_clipper import obs_setup

        config = self.config
        if config is None:
            raise ValueError("сначала исправьте config.toml")
        return obs_setup.inspect(config).payload()

    def setup_obs(self) -> dict[str, Any]:
        """Make OBS's profile, scenes and WebSocket for the clipper (OBS closed)."""
        from finals_clipper import obs_setup
        from finals_clipper.i18n import tr
        from finals_clipper.paths import default_clip_dir
        from finals_clipper.settings import save_changes

        config = self.config
        if config is None:
            raise ValueError("сначала исправьте config.toml")
        dirs = config.review.recordings_dirs
        # OBS's own files (saved buffers, recordings) beside the clips, on the drive the
        # player chose for them: "<clips> - записи".
        clips = config.clip.output_dir if config.clip.output_dir.name else default_clip_dir()
        rec_dir = dirs[0] if dirs else clips.with_name(f"{clips.name} - {tr('записи')}")
        try:
            result = obs_setup.apply(config, rec_dir=rec_dir)
        except obs_setup.SetupError as exc:
            raise ValueError(str(exc)) from None
        changes: dict[str, Any] = {}
        if result.exe != config.obs.process.exe:
            changes["obs.process.exe"] = str(result.exe)
        if not dirs:  # the recordings page shows OBS's folder
            changes["review.recordings_dirs"] = [str(rec_dir)]
        if changes:
            save_changes(self.config_path, changes)
            self._config.clear()
        self._obs.clear()
        state = self.obs_setup_state()
        backup = str(result.backup) if result.backup else None
        return {**state, "done": result.done, "backup": backup}

    def set_autostart(self, on: bool) -> bool:
        from finals_clipper import autostart

        try:
            if on:
                autostart.enable(self.config_path)
            else:
                autostart.disable()
        except autostart.AutostartError as exc:
            raise ValueError(str(exc)) from None
        return autostart.is_enabled()

    def make_report(self, *, reveal: bool = False) -> Path:
        """The problem report zip (next to the log), shown in Explorer when `reveal`."""
        import contextlib
        import os

        from finals_clipper import report, share

        config = self.config
        log_file = (
            config.session.log_file if config else self.config_path.parent / "logs/session.log"
        )
        logs = sorted(log_file.parent.glob(log_file.name + "*"))
        names = {self._password_env(), "OBS_WS_PASSWORD"}
        exe = config.obs.process.exe if config else None
        path = report.build(
            log_file.parent,
            config_path=self.config_path,
            logs=logs,
            status=self.status_payload,
            obs_setup=self.obs_setup_state,
            secrets=[os.environ.get(n, "") for n in names],
            machine=lambda: report.machine_info(exe),
        )
        if reveal:
            with contextlib.suppress(share.ShareError, OSError):  # the page says where it is
                share.reveal(path)
        return path

    def request_restart(self) -> None:
        if not self.can_restart:
            raise ValueError(
                "это приложение не умеет перезапускаться само: закройте и запустите его"
            )
        self.restart_requested = True
        self.quit.set()

    @property
    def config(self) -> AppConfig | None:
        config, _ = self._config.get()
        return config  # type: ignore[no-any-return]

    def output_dir(self) -> Path | None:
        if self._output_override is not None:
            return self._output_override
        config = self.config
        return config.clip.output_dir if config else None

    def _check_obs(self) -> Check:
        config = self.config
        if config is None:
            return Check("obs", "OBS", Level.OFF, "нет конфига")
        if config.session.recorder == "builtin":
            return self._check_builtin(config)
        game = self._game.get()
        check = self._obs_probe(
            config.obs,
            query=lambda: self.obs.read(config.obs),
            game_running=game.level is not Level.OFF,
            game_fullscreen=any(k == "изображение" and "в окне" not in v for k, v in game.details),
        )
        if check.level is Level.OK:
            return check  # connected and capturing: whatever its files say, it works
        from finals_clipper import obs_setup

        try:
            setup = obs_setup.inspect(config)
        except (OSError, ValueError):
            return check
        if setup.ready or setup.exe is None:  # not installed: the probe says so already
            return check
        summary = (
            "OBS не настроен для клиппера ("
            + "; ".join(setup.problems)
            + "): Настройки → «Настройка OBS»"
        )
        return Check("obs", "OBS", Level.WARN, summary, check.details)

    def _check_builtin(self, config: AppConfig) -> Check:
        """The built-in recorder's card, in OBS's place."""
        b = config.builtin
        details = [
            ("кодек", f"{b.codec} cq {b.cq}, {b.fps} к/с"),
            ("буфер", f"{b.buffer_s:g} с на диске"),
            ("звук", "только игра" if b.audio else "без звука"),
        ]
        recorder = self._builtin_recorder()
        if recorder is None:
            return Check("obs", "Запись", Level.OFF, "встроенный: запустится с игрой", details)
        details.append(("папка буфера", str(recorder.folder)))
        if recorder.alive():
            what = "буфер идёт (матч)" if recorder.recording else "ждёт матч"
            return Check("obs", "Запись", Level.OK, f"встроенный: окно игры, {what}", details)
        if self._game.get().level is Level.OFF:
            return Check("obs", "Запись", Level.OFF, "встроенный: ждёт игру", details)
        problem = recorder.problem() or "не идёт"
        return Check("obs", "Запись", Level.WARN, f"встроенный: {problem}", details)

    def obs_frame(self) -> bytes | None:
        """The last picture of what records the game (OBS's game capture, or the built-in
        capture's latest frame as JPEG), or None if there is none."""
        recorder = self._builtin_recorder()
        if recorder is not None:
            frame = recorder.latest_frame()
            if frame is None:
                return None
            import cv2

            ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            return jpeg.tobytes() if ok else None
        state = self.obs.last
        return state.frame if state else None

    def _has_obs_frame(self) -> bool:
        recorder = self._builtin_recorder()
        if recorder is not None:
            return recorder.latest_frame() is not None
        return self.obs.last is not None and self.obs.last.frame is not None

    def _builtin_recorder(self) -> BuiltinRecorder | None:
        from finals_clipper.builtin_capture import BuiltinRecorder

        recorder = self.session.recorder if self.session else None
        return recorder if isinstance(recorder, BuiltinRecorder) else None

    def _check_clips(self) -> tuple[Check, list[Any]]:
        out = self.output_dir()
        if out is None:
            return Check("clips", "Клипы", Level.OFF, "нет конфига"), []
        config = self.config
        return check_clips(out, min_free_gb=config.session.min_free_gb if config else 20.0)

    def status_payload(self) -> dict[str, Any]:
        config, config_check = self._config.get()
        clips_check, clips = self._clips.get()
        live = self.live.snapshot() if self.live else None
        checks = [
            self._game.get(),
            self._source_check(live),
            self._detector_check(config, live),
            self._obs.get(),
            check_session(config, self.session.snapshot() if self.session else None),
            clips_check,
            config_check,
        ]
        return {
            "checks": [c.payload() for c in checks],
            "live": live,
            "clips": [asdict(c) for c in clips],
            "obs_frame": self._has_obs_frame(),
            "developer": self.developer,
        }

    def _check_game(self) -> Check:
        config = self.config
        names = config.game.process_names if config else GameConfig().process_names
        try:
            state = self._locate(names)
        except OSError as exc:
            return Check("game", "Игра", Level.ERROR, f"не удалось проверить: {exc}")
        return check_game(state, config.capture.template_resolution if config else None)

    def _source_check(self, live: dict[str, Any] | None) -> Check:
        if live is None:
            return Check("source", "Захват", Level.OFF, "источник кадров не запущен")
        size = live["frame_size"]
        details = [
            ("источник", live["source"]),
            ("кадр", f"{size[0]}×{size[1]}" if size else "—"),
            ("берётся", "полоса с надписями" if live.get("cropped") else "весь кадр, для превью"),
            ("кадров/с", f"{live['fps']:g}"),
            ("кадров всего", str(live["frames"])),
        ]
        if live["error"]:
            return Check("source", "Захват", Level.ERROR, live["error"], details)
        if live["finished"]:
            return Check("source", "Захват", Level.OFF, "запись закончилась", details)
        if not live["frames"]:
            return Check("source", "Захват", Level.WARN, "ждём первый кадр…", details)
        if live["fps"] == 0:
            return Check("source", "Захват", Level.WARN, "кадры не приходят", details)
        return Check(
            "source", "Захват", Level.OK, f"{live['source']}, {live['fps']:g} кадр/с", details
        )

    def _detector_check(self, config: AppConfig | None, live: dict[str, Any] | None) -> Check:
        if config is None:
            return Check("detector", "Детектор", Level.OFF, "нет конфига")
        if live is None:
            return Check("detector", "Детектор", Level.OFF, "нет источника кадров")
        details: list[tuple[str, str]] = []
        level = Level.OK
        for track in live["tracks"]:
            if track["error"]:
                level = Level.ERROR
                details.append((track["kind"], track["error"]))
            else:
                details.append(
                    (track["kind"], f"score {track['score']:.2f} / порог {track['threshold']}")
                )
        size, res = live["frame_size"], config.capture.template_resolution
        if size and res and tuple(size) != tuple(res):
            details.append(
                (
                    "разрешение",
                    f"кадр {size[0]}×{size[1]}, шаблоны сняты под {res[0]}×{res[1]}: "
                    f"масштаб ×{size[1] / res[1]:.3g}",
                )
            )
        if live["gate"]:
            state = "мёртв: новые события не засчитываются" if live["dead"] else "жив"
            details.append(("игрок", state))
        events = [e for e in live["events"] if e["counted"]]
        skipped = len(live["events"]) - len(events)
        details.append(
            ("событий", f"{len(events)}" + (f" (ещё {skipped} не ваших)" if skipped else ""))
        )
        if level is Level.ERROR:
            summary = "шаблоны не подходят к кадру"
        elif events:
            summary = f"работает, последнее: {events[0]['kind']} {events[0]['confidence']:.2f}"
        else:
            summary = "работает, событий пока нет"
        return Check("detector", "Детектор", level, summary, details)

    def clip_file(self, relative: str) -> Path:
        """A clip in the clip folder that has a sidecar naming it; nothing else is served."""
        out = self.output_dir()
        if out is None:
            raise NotFoundError(relative)
        from finals_clipper.paths import inside

        path = inside(out, relative)
        if path is None or path.suffix not in CLIP_TYPES or not path.is_file():
            raise NotFoundError(relative)
        try:
            sidecar = ClipSidecar.model_validate_json(path.with_suffix(".json").read_bytes())
        except (OSError, ValueError):
            raise NotFoundError(relative) from None
        if sidecar.clip != path.name:
            raise NotFoundError(relative)
        return path
