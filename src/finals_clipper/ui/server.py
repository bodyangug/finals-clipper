"""State behind the status page (served by `web.py`).

It reports checks and serves previews, and saves the settings. The session, when on, runs
beside it (`session.py`): the page only shows its state.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from finals_clipper.config import GameConfig
from finals_clipper.game import GameState, find_game
from finals_clipper.ui.status import (
    Check,
    Level,
    check_clips,
    check_config,
    check_game,
    check_session,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    import numpy as np

    from finals_clipper.config import AppConfig
    from finals_clipper.session import SessionRunner
    from finals_clipper.ui.live import LiveDetector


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
        session: SessionRunner | None = None,
    ) -> None:
        self.session = session
        self.config_path = config_path
        self.live = live
        self._output_override = output_dir
        self._locate = locate
        self._config = _Cached(3.0, lambda: check_config(config_path))
        self._clips = _Cached(5.0, self._check_clips)
        self._game = _Cached(2.0, self._check_game)
        self.quit = threading.Event()  # set: the app stops (a restart, or the tray's Quit)
        self.restart_requested = False
        self.port = 0  # the server's, once it listens: a restart asks for it again

    # --- settings page ------------------------------------------------------------------

    def settings_payload(self) -> dict[str, Any]:
        from finals_clipper import autostart
        from finals_clipper.settings import read_settings

        form = read_settings(self.config_path)
        form["autostart"] = autostart.is_enabled() if sys.platform == "win32" else None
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

        from finals_clipper import report, share

        config = self.config
        log_file = (
            config.session.log_file if config else self.config_path.parent / "logs/session.log"
        )
        logs = sorted(log_file.parent.glob(log_file.name + "*"))
        path = report.build(
            log_file.parent,
            config_path=self.config_path,
            logs=logs,
            status=self.status_payload,
        )
        if reveal:
            with contextlib.suppress(share.ShareError, OSError):  # the page says where it is
                share.reveal(path)
        return path

    def request_restart(self) -> None:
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

    def _check_recording(self) -> Check:
        """What records the game: the capture's state and settings."""
        key, title = "recording", "Запись"
        config = self.config
        if config is None:
            return Check(key, title, Level.OFF, "нет конфига")
        r = config.recording
        details = [
            ("кодек", f"{r.codec} cq {r.cq}, {r.fps} к/с"),
            ("буфер", f"{r.buffer_s:g} с на диске"),
            ("звук", "только игра" if r.audio else "без звука"),
        ]
        if self.session is None:
            return Check(key, title, Level.OFF, "сессия выключена", details)
        recorder = self.session.recorder
        details.append(("папка буфера", str(recorder.folder)))
        if recorder.alive():
            what = "буфер идёт (матч)" if recorder.recording else "ждёт матч"
            return Check(key, title, Level.OK, f"окно игры, {what}", details)
        if self._game.get().level is Level.OFF:
            return Check(key, title, Level.OFF, "ждёт игру", details)
        return Check(key, title, Level.WARN, recorder.problem() or "не идёт", details)

    def _captured(self) -> np.ndarray | None:
        return self.session.recorder.latest_frame() if self.session else None

    def capture_frame(self) -> bytes | None:
        """The recorder's latest small frame as JPEG, or None if there is none."""
        frame = self._captured()
        if frame is None:
            return None
        import cv2

        ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return jpeg.tobytes() if ok else None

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
            self._check_recording(),
            check_session(config, self.session.snapshot() if self.session else None),
            clips_check,
            config_check,
        ]
        return {
            "checks": [c.payload() for c in checks],
            "live": live,
            "clips": [asdict(c) for c in clips],
            "captured": self._captured() is not None,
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
