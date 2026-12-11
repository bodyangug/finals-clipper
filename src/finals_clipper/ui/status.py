"""Health checks shown on the status page. Each returns a `Check`: a traffic light and details.

Checks only look: they read files, list folders and try a TCP connection. They never start,
stop or change anything.
"""

from __future__ import annotations

import os
import shutil
import socket
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from finals_clipper.config import ConfigError, load_config
from finals_clipper.detectors.template import TemplateDetector, TemplateError
from finals_clipper.process import read_sidecars

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path

    from finals_clipper.config import AppConfig, ObsConfig
    from finals_clipper.game import GameState


class Level(StrEnum):
    OK = "ok"
    WARN = "warn"
    ERROR = "error"
    OFF = "off"  # not set up yet / not applicable


@dataclass(frozen=True, slots=True)
class Check:
    key: str
    title: str
    level: Level
    summary: str
    details: list[tuple[str, str]] = field(default_factory=list)

    def payload(self) -> dict[str, Any]:
        data = asdict(self)
        data["details"] = [list(d) for d in self.details]
        return data


def worst(levels: list[Level]) -> Level:
    order = [Level.ERROR, Level.WARN, Level.OFF, Level.OK]
    return next((lvl for lvl in order if lvl in levels), Level.OK)


def check_config(path: Path) -> tuple[AppConfig | None, Check]:
    try:
        config = load_config(path)
    except ConfigError as exc:
        return None, Check("config", "Конфиг", Level.ERROR, str(exc), [("файл", str(path))])

    details: list[tuple[str, str]] = [("файл", str(path))]
    levels: list[Level] = []
    for kind, rule in config.detection.items():
        try:
            detector = TemplateDetector.from_files(rule.templates)
            w, h = detector.max_size
            details.append(
                (
                    kind.value,
                    f"{len(rule.templates)} шабл. до {w}×{h}, порог {rule.threshold}, "
                    f"{rule.consecutive_frames} кадр., пауза {rule.cooldown_s:g} с",
                )
            )
            levels.append(Level.OK)
        except (TemplateError, OSError) as exc:
            details.append((kind.value, f"шаблоны не читаются: {exc}"))
            levels.append(Level.ERROR)
    if not config.detection:
        levels.append(Level.ERROR)
        details.append(("события", "в конфиге нет ни одного [detection.*]"))
    res = config.capture.template_resolution
    details.append(("шаблоны сняты под", f"{res[0]}×{res[1]}" if res else "не указано"))
    level = worst(levels)
    names = ", ".join(k.value for k in config.detection) or "нет событий"
    summary = f"события: {names}" if level is Level.OK else "есть ошибки в шаблонах"
    return config, Check("config", "Конфиг", level, summary, details)


def check_game(state: GameState, template_resolution: tuple[int, int] | None) -> Check:
    name = state.process_name
    focus = state.foreground_process or "—"
    if not state.running:
        details = [("процесс", f"{name} не найден"), ("сейчас в фокусе", focus)]
        return Check("game", "Игра", Level.OFF, "игра не запущена", details)
    details = [("процесс", f"{name}, PID {', '.join(map(str, state.pids))}")]
    window = state.window
    if window is None:
        details.append(("окно", "не найдено"))
        return Check("game", "Игра", Level.WARN, "процесс есть, окна нет (загружается?)", details)
    w, h = window.size
    mode = "на весь экран / без рамки" if window.fills_monitor else "в окне"
    monitor = window.monitor_device.removeprefix("\\\\.\\")
    details += [
        ("окно", window.title or "без заголовка"),
        ("изображение", f"{w}×{h}, {mode}"),
        ("монитор", monitor + (" (основной)" if window.primary else "")),
        ("в фокусе", "да" if state.foreground else f"нет, в фокусе {focus}"),
    ]
    if window.minimized:
        return Check("game", "Игра", Level.WARN, "игра свёрнута", details)
    if template_resolution and (w, h) != tuple(template_resolution):
        tw, th = template_resolution
        summary = f"изображение {w}×{h}, а шаблоны сняты под {tw}×{th}: нужна перекалибровка"
        return Check("game", "Игра", Level.WARN, summary, details)
    summary = f"запущена, {w}×{h} {mode}" + ("" if state.foreground else ", не в фокусе")
    return Check("game", "Игра", Level.OK, summary, details)


def port_open(host: str, port: int, timeout_s: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def check_obs(obs: ObsConfig, *, probe_port: Callable[[str, int], bool] = port_open) -> Check:
    exe = obs.process.exe
    installed = exe.is_file()
    listening = probe_port(obs.host, obs.port)
    password = bool(os.environ.get(obs.password_env))
    details = [
        ("obs64.exe", str(exe) if installed else f"не найден: {exe}"),
        ("WebSocket", f"{obs.host}:{obs.port} " + ("отвечает" if listening else "не отвечает")),
        (
            "пароль",
            f"задан в {obs.password_env}" if password else f"переменная {obs.password_env} пуста",
        ),
        ("профиль / сцены", f"{obs.process.profile} / {obs.process.collection}"),
    ]
    if not installed:
        return Check("obs", "OBS", Level.ERROR, "OBS не установлен по пути из конфига", details)
    if listening and password:
        return Check("obs", "OBS", Level.OK, "запущен, WebSocket отвечает", details)
    if listening:
        return Check("obs", "OBS", Level.WARN, "WebSocket отвечает, но пароль не задан", details)
    summary = "не запущен или WebSocket выключен (клиппер будет запускать его сам)"
    return Check("obs", "OBS", Level.OFF, summary, details)


@dataclass(frozen=True, slots=True)
class ClipInfo:
    path: str  # relative to the clip folder, with forward slashes
    score: int
    counts: dict[str, int]
    recorded_at: str
    created_at: str
    size_mb: float


def recent_clips(output_dir: Path, limit: int = 12) -> list[ClipInfo]:
    found: list[tuple[datetime, ClipInfo]] = []
    for path, sidecar in read_sidecars(output_dir):
        clip = path.with_name(sidecar.clip)
        if not clip.is_file():
            continue
        info = ClipInfo(
            path=clip.relative_to(output_dir).as_posix(),
            score=sidecar.score,
            counts={k.value: n for k, n in sidecar.counts.items()},
            recorded_at=sidecar.recorded_at.isoformat(timespec="seconds"),
            created_at=sidecar.created_at.isoformat(timespec="seconds"),
            size_mb=round(clip.stat().st_size / 2**20, 1),
        )
        found.append((sidecar.recorded_at, info))
    found.sort(key=lambda item: item[0], reverse=True)
    return [info for _, info in found[:limit]]


def check_clips(output_dir: Path, *, min_free_gb: float = 20.0) -> tuple[Check, list[ClipInfo]]:
    clips = recent_clips(output_dir)
    total = sum(1 for _ in read_sidecars(output_dir))
    probe = output_dir if output_dir.exists() else output_dir.anchor or output_dir
    try:
        free_gb = shutil.disk_usage(probe).free / 2**30
    except OSError:
        free_gb = -1.0
    details = [
        ("папка", str(output_dir) + ("" if output_dir.exists() else " (появится с первым клипом)")),
        ("свободно", f"{free_gb:.0f} ГБ" if free_gb >= 0 else "диск не найден"),
        ("клипов", str(total)),
    ]
    if free_gb < 0:
        return Check("clips", "Клипы", Level.ERROR, "диск папки клипов недоступен", details), clips
    if free_gb < min_free_gb:
        summary = f"мало места: {free_gb:.0f} ГБ"
        return Check("clips", "Клипы", Level.WARN, summary, details), clips
    summary = f"{total} клипов, свободно {free_gb:.0f} ГБ" if total else "клипов пока нет"
    return Check("clips", "Клипы", Level.OK, summary, details), clips
