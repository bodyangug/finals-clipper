"""Health checks shown on the status page. Each returns a `Check`: a traffic light and details.

Checks only look: they read files and list folders. They never start, stop or change anything.
"""

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from finals_clipper.clip_files import read_sidecars
from finals_clipper.config import ConfigError, load_config
from finals_clipper.detectors.template import TemplateDetector, TemplateError
from finals_clipper.notify import plural

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from finals_clipper.config import AppConfig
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
            scales = ", ".join(f"{s:g}" for s in rule.scales)
            details.append(
                (
                    kind.value,
                    f"{len(rule.templates)} шабл. до {w}×{h} × масштабы {scales}, "
                    f"порог {rule.threshold}, "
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
        details.append(("шаблоны", f"сняты под {tw}×{th}, масштабируются ×{h / th:.3g}"))
    summary = f"запущена, {w}×{h} {mode}" + ("" if state.foreground else ", не в фокусе")
    return Check("game", "Игра", Level.OK, summary, details)


@dataclass(frozen=True, slots=True)
class ClipInfo:
    path: str  # relative to the clip folder, with forward slashes
    score: int
    counts: dict[str, int]
    recorded_at: str
    created_at: str
    size_mb: float
    title: str | None = None  # the name it was given by hand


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
            title=sidecar.title,
        )
        found.append((sidecar.recorded_at, info))
    found.sort(key=lambda item: item[0], reverse=True)
    return [info for _, info in found[:limit]]


PHASES = {
    "idle": "ждёт игру",
    "starting": "запускаю захват…",
    "waiting": "ждёт матч",
}


def _saved_text(saved: dict[str, Any]) -> str:
    if saved["error"]:
        return f"ошибка: {saved['error']}"
    if saved["deferred"]:
        return "сохранён, нарежется после матча"
    return ", ".join(saved["clips"]) or "пробный: не сохранён"


def check_session(config: AppConfig | None, snapshot: dict[str, Any] | None) -> Check:
    """The session: waiting for the game, a match going on, clips being compressed."""
    key, title = "session", "Сессия"
    if config is None:
        return Check(key, title, Level.OFF, "нет конфига")
    if not config.session.enabled or snapshot is None:
        return Check(
            key,
            title,
            Level.OFF,
            "выключена: включите «Работать с игрой» в настройках",
            [("что делает", "следит за игрой и сохраняет клипы ваших моментов в матчах")],
        )
    live, tidy, phase = snapshot["live"], snapshot["tidy"], snapshot["phase"]
    dry = " (пробный прогон: только журнал, без клипов)" if live["dry_run"] else ""
    details: list[tuple[str, str]] = [
        ("что делает", f"сохраняет клип ~15 с после последнего события{dry}"),
        (
            "матчи",
            f"с появления HUD матча до {config.session.match_end_s:g} с "
            "без него и без полосы смерти",
        ),
    ]
    if live["waiting"]:
        details.append(("ждут сохранения", str(live["waiting"])))
    details += [
        (f"{saved['at']} событий {saved['events']}", _saved_text(saved))
        for saved in reversed(live["saved"])
    ]
    if snapshot["view"]:
        details.append(("сейчас", snapshot["view"]))
    if tidy["encoding"] is not None:
        details.append(("сжатие клипов", f"{round(100 * tidy['encoding'])}%"))
    if tidy["clips"] or tidy["failed"]:
        text = f"{tidy['clips']}, освобождено {tidy['freed_gb']:g} ГБ"
        if tidy["failed"]:
            text += f"; не вышло: {tidy['failed']} (журнал)"
        details.append(("сжато клипов", text))
    details += [("журнал", line) for line in snapshot["log"][-5:]]

    if phase == "error":
        return Check(key, title, Level.WARN, snapshot["error"] or "ошибка", details)
    quiet = live["quiet_matches"]
    if quiet >= 2 and phase != "recording":
        summary = (
            f"{quiet} {plural(quiet, 'матч', 'матча', 'матчей')} подряд без событий: "
            "детектор, похоже, не видит плашки игры "
            "(масштаб интерфейса, разрешение, язык)"
        )
        return Check(key, title, Level.WARN, summary, details)
    if phase == "recording":
        summary = f"матч идёт, буфер включён; клипов: {live['clips']}"
        if live["to_cut"]:
            summary += f", нарежется после матча: {live['to_cut']}"
    elif tidy["encoding"] is not None:
        summary = f"сжимает клипы, {round(100 * tidy['encoding'])}%"
    else:
        summary = PHASES.get(phase, phase)
    return Check(key, title, Level.OK, summary, details)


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
    clips_word = plural(total, "клип", "клипа", "клипов")
    summary = f"{total} {clips_word}, свободно {free_gb:.0f} ГБ" if total else "клипов пока нет"
    return Check("clips", "Клипы", Level.OK, summary, details), clips
