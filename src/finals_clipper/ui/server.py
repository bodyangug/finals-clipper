"""State behind the status page (served by `web.py`).

Read-only: it reports checks, serves previews and plays existing clips. Nothing on the page
starts, stops or deletes anything; session mode, when on, runs beside it (`session.py`) and
the page only shows its state.
"""

from __future__ import annotations

import threading
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from finals_clipper.config import GameConfig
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
        game = self._game.get()
        return self._obs_probe(
            config.obs,
            query=lambda: self.obs.read(config.obs),
            game_running=game.level is not Level.OFF,
            game_fullscreen=any(k == "изображение" and "в окне" not in v for k, v in game.details),
        )

    def obs_frame(self) -> bytes | None:
        """The last picture of OBS's game capture, or None if it has none."""
        state = self.obs.last
        return state.frame if state else None

    def _check_clips(self) -> tuple[Check, list[Any]]:
        out = self.output_dir()
        if out is None:
            return Check("clips", "Клипы", Level.OFF, "нет конфига"), []
        return check_clips(out)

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
            "obs_frame": self.obs_frame() is not None,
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
        base = out.resolve()
        path = (base / relative).resolve()
        if base not in path.parents or path.suffix not in CLIP_TYPES or not path.is_file():
            raise NotFoundError(relative)
        try:
            sidecar = ClipSidecar.model_validate_json(path.with_suffix(".json").read_bytes())
        except (OSError, ValueError):
            raise NotFoundError(relative) from None
        if sidecar.clip != path.name:
            raise NotFoundError(relative)
        return path
