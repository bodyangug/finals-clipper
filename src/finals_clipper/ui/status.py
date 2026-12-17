"""Health checks shown on the status page. Each returns a `Check`: a traffic light and details.

Checks only look: they read files, list folders, try a TCP connection and ask OBS about its
state. They never start, stop or change anything.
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
from finals_clipper.game import find_processes
from finals_clipper.notify import plural
from finals_clipper.obs import CAPTURE_MODES, ObsAuthError, ObsError
from finals_clipper.obs_launcher import crashed_last_time, sentinel_dir
from finals_clipper.process import read_sidecars

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path

    from finals_clipper.config import AppConfig, ObsConfig
    from finals_clipper.game import GameState
    from finals_clipper.obs import ObsState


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


def port_open(host: str, port: int, timeout_s: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def process_running(exe_name: str) -> bool:
    return bool(find_processes([exe_name]))


CAPTURE_ANY_FULLSCREEN = CAPTURE_MODES["any_fullscreen"]


def _clock(seconds: float) -> str:
    m, sec = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def check_obs(
    obs: ObsConfig,
    *,
    probe_port: Callable[[str, int], bool] = port_open,
    is_running: Callable[[str], bool] = process_running,
    query: Callable[[], ObsState] | None = None,
    game_running: bool = False,
    game_fullscreen: bool = False,
    crashed: Callable[[], bool] = lambda: crashed_last_time(sentinel_dir()),
) -> Check:
    """OBS: installed, running, WebSocket reachable and, through it, whether it sees the game.

    `query` asks OBS over its WebSocket; it is called only when the port answers and a password
    is set, and the password itself never appears in the result.
    """
    exe = obs.process.exe
    installed = exe.is_file()
    running = is_running(exe.name)
    listening = probe_port(obs.host, obs.port)
    password = bool(os.environ.get(obs.password_env))
    details = [
        ("obs64.exe", str(exe) if installed else f"не найден: {exe}"),
        ("процесс", "запущен" if running else "не запущен"),
        ("WebSocket", f"{obs.host}:{obs.port} " + ("отвечает" if listening else "не отвечает")),
        (
            "пароль",
            f"задан в {obs.password_env}" if password else f"переменная {obs.password_env} пуста",
        ),
        ("профиль / сцены", f"{obs.process.profile} / {obs.process.collection}"),
    ]
    if not installed:
        return Check("obs", "OBS", Level.ERROR, "OBS не установлен по пути из конфига", details)
    if not listening:
        if running:
            summary = (
                "запущен, но WebSocket выключен: запись вручную работает, "
                "управлять OBS клиппер не сможет (Инструменты → Настройки сервера WebSocket)"
            )
            return Check("obs", "OBS", Level.WARN, summary, details)
        if crashed():
            summary = (
                "в прошлый раз закрылся аварийно: при запуске спросит про безопасный режим, "
                "скрытым его не запустить. Откройте OBS сами, ответьте «Нет» и закройте"
            )
            return Check("obs", "OBS", Level.WARN, summary, details)
        summary = (
            "не запущен (клиппер будет запускать его сам)"
            if obs.process.manage
            else "не запущен: клиппер настроен не запускать OBS, запустите его сами"
        )
        return Check("obs", "OBS", Level.OFF, summary, details)
    if query is None:
        return Check("obs", "OBS", Level.OK, "запущен, WebSocket отвечает", details)
    try:  # without a password too: OBS may run its WebSocket without one on purpose
        state = query()
    except ObsAuthError as exc:
        if not password:
            summary = "WebSocket просит пароль, а он не задан: Настройки → «Пароль OBS»"
            return Check("obs", "OBS", Level.WARN, summary, details)
        return Check("obs", "OBS", Level.ERROR, str(exc), details)
    except ObsError as exc:
        return Check("obs", "OBS", Level.ERROR, str(exc), details)
    details[1:2] = [("версия", state.version), ("сцена", state.scene)]
    recording = (f"идёт, {_clock(state.record_s)}" if state.recording else "не идёт") + (
        f" → {state.record_dir}" if state.record_dir else ""
    )
    details.append(("запись", recording))
    rec_note = f", идёт запись {_clock(state.record_s)}" if state.recording else ""
    if state.capture_source is None:
        details.append(("захват игры", "нет в сцене"))
        summary = f"в сцене «{state.scene}» нет источника «Захват игры»: игра в запись не попадёт"
        return Check("obs", "OBS", Level.WARN, summary, details)
    if not state.capture_visible:
        details.append(("захват игры", f"«{state.capture_source}» выключен в сцене"))
        summary = f"источник «{state.capture_source}» выключен (скрыт) в сцене «{state.scene}»"
        return Check("obs", "OBS", Level.WARN, summary, details)
    picture = "есть картинка" if state.capturing else "пусто"
    details.append(("захват игры", f"«{state.capture_source}»: {picture}"))
    if state.capture_target:
        details.append(("цель захвата", state.capture_target))
    if state.capturing:
        return Check("obs", "OBS", Level.OK, f"захватывает игру{rec_note}", details)
    if state.capture_problem:
        details.append(("почему пусто", state.capture_problem))
    if game_running:
        summary = (
            f"игра запущена, но OBS её не захватывает: «{state.capture_source}» пустой{rec_note}"
        )
        if state.capture_target == CAPTURE_ANY_FULLSCREEN and not game_fullscreen:
            summary += "; захват ждёт полноэкранное приложение, а игра в окне"
        return Check("obs", "OBS", Level.WARN, summary, details)
    return Check("obs", "OBS", Level.OK, f"подключён, ждёт игру{rec_note}", details)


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
    "starting": "запускаю OBS…",
    "waiting": "ждёт матч",
    "recording": "пишет сессию",
}


def check_session(config: AppConfig | None, snapshot: dict[str, Any] | None) -> Check:
    """Session mode: recording the game with OBS and cutting clips after it (`session.py`)."""
    title = "Сессия"
    if config is None:
        return Check("session", title, Level.OFF, "нет конфига")
    if not config.session.enabled or snapshot is None:
        return Check(
            "session",
            title,
            Level.OFF,
            "выключена: включите «Работать с игрой» в настройках",
            [("что делает", "следит за игрой и сохраняет клипы ваших моментов в матчах")],
        )
    s = config.session
    live = snapshot.get("live")
    after = "режет клипы" if s.process else "ничего не режет"
    if s.process and not s.process_during_game:
        after += " (после выхода из игры)"
    after += ", запись удаляет" if s.delete_source else ", запись оставляет"
    if s.match_only:
        when = (
            f"только матчи: с появления HUD матча до {s.match_end_s:g} с "
            "без него и без полосы смерти"
        )
    else:
        when = f"через {s.start_after_s:g} с после запуска игры, до её выхода"
    details: list[tuple[str, str]] = [("запись", when), ("после записи", after)]
    if live is not None:
        details = [
            ("матчи", when.replace("только матчи: ", "")),
            (
                "живой режим",
                (
                    "встроенный буфер"
                    if config.session.recorder == "builtin"
                    else "буфер повтора OBS"
                )
                + "; клип сохраняется ~15 с после последнего события"
                + (" — пробный: только журнал, без клипов" if live["dry_run"] else ""),
            ),
        ]
        if live["waiting"]:
            details.append(("ждут сохранения", str(live["waiting"])))
        for saved in reversed(live["saved"]):
            text = saved["error"] and f"ошибка: {saved['error']}"
            if not text and saved.get("deferred"):
                text = "сохранён, нарежется после матча"
            text = text or (", ".join(saved["clips"]) or "пробный: не сохранён")
            details.append((f"{saved['at']} событий {saved['events']}", text))
    if snapshot.get("view"):
        details.append(("сейчас", snapshot["view"]))
    proc = snapshot["processing"]
    busy = proc["busy"]
    if busy and busy["stage"] == "сжатие":
        details.append(("сжатие клипов", f"{round(100 * busy['share'])}%"))
    elif busy:
        details.append(
            ("нарезка", f"{busy['recording']}: {busy['stage']} {round(100 * busy['share'])}%")
        )
    encoded = proc.get("encoded")
    if encoded and (encoded["clips"] or encoded["failed"]):
        text = f"{encoded['clips']}, освобождено {encoded['freed_gb']:g} ГБ"
        if encoded["failed"]:
            text += f"; не вышло: {encoded['failed']} (журнал)"
        details.append(("сжато клипов", text))
    if proc["queued"]:
        label = "после выхода из игры" if proc.get("waiting_for_game") else "в очереди"
        details.append((label, ", ".join(proc["queued"])))
    for done in reversed(proc["history"]):
        when = done["finished_at"][11:16]
        if done["error"]:
            text = f"ошибка: {done['error']}"
        else:
            text = f"клипов {done['clips']}"
            if done["kept"]:
                text += f", уже были {done['kept']}"
            if done["deleted"]:
                text += ", запись удалена"
            if done.get("old_recordings"):
                text += f", удалено старых записей: {done['old_recordings']}"
        details.append((f"{when} {done['recording']}", text))
    builtin = config.session.recorder == "builtin"
    if builtin:
        pass  # the capture has its own card, and stops with the game
    elif snapshot["closing_in_s"] is not None:
        details.append(("OBS", f"закроется через {_clock(snapshot['closing_in_s'])}"))
    elif snapshot["obs_ours"]:
        details.append(("OBS", "запущен клиппером, закроется после игры"))
    details += [("журнал", line) for line in snapshot["log"][-5:]]

    phase = snapshot["phase"]
    if phase == "error":
        return Check("session", title, Level.WARN, snapshot["error"] or "ошибка", details)
    quiet = live.get("quiet_matches", 0) if live is not None else 0
    if quiet >= 2 and phase != "recording":
        summary = (
            f"{quiet} {plural(quiet, 'матч', 'матча', 'матчей')} подряд без событий: "
            "детектор, похоже, не видит плашки игры "
            "(масштаб интерфейса, разрешение, язык)"
        )
        return Check("session", title, Level.WARN, summary, details)
    if phase == "recording" and snapshot["foreign"]:
        summary = "OBS уже писал до игры: эту запись клиппер не трогает"
    elif phase == "recording" and live is not None:
        summary = f"матч идёт, буфер включён; клипов: {live['clips']}"
        if live.get("to_cut"):
            summary += f", нарежется после матча: {live['to_cut']}"
    elif phase == "recording" and snapshot["recording_s"] is not None:
        what = "матч" if snapshot.get("match_only") else "сессию"
        summary = f"пишет {what} {_clock(snapshot['recording_s'])}"
    elif busy and busy["stage"] == "сжатие":
        summary = f"сжимает клипы, {round(100 * busy['share'])}%"
    elif busy:
        summary = f"режет клипы из {busy['recording']}"
    elif phase == "starting" and s.recorder == "builtin":
        summary = "запускаю захват…"
    else:
        summary = PHASES.get(phase, phase)
    return Check("session", title, Level.OK, summary, details)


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
