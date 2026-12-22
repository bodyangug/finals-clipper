"""The settings page's side of `config.toml`: the fields it shows, and saving them.

The file stays the one source of truth, comments and all: changes are written into it
with tomlkit, which keeps everything it does not touch as it was. Nothing is written
unless the whole file still validates, and the previous version is kept as
`config.toml.bak`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import tomlkit
from tomlkit.exceptions import TOMLKitError

from finals_clipper.config import (
    SAVE_HOTKEYS,
    AppConfig,
    ConfigError,
    drop_retired,
    parse_config,
    read_config_text,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tomlkit.container import Container
    from tomlkit.items import Table


class SettingsError(ValueError):
    """A value or a file the settings page cannot save; the message is for the page."""


@dataclass(frozen=True, slots=True)
class Setting:
    key: str  # dotted path in the TOML file, e.g. "clip.encode.cq"
    label: str
    kind: str  # bool, int, float, text, path, choice
    help: str = ""
    choices: tuple[tuple[str, str], ...] = ()  # (value, label)
    minimum: float | None = None
    maximum: float | None = None
    advanced: bool = False  # shown in developer mode only
    allow_empty: bool = False  # text: "" is a value ("none"), not a mistake


@dataclass(frozen=True, slots=True)
class Section:
    title: str
    settings: tuple[Setting, ...]
    note: str = ""


SECTIONS = (
    Section(
        "Сессия",
        (
            Setting(
                "session.enabled",
                "Работать с игрой",
                "bool",
                "Следить за игрой: держать буфер записи во время матча, ловить события, "
                "сохранять клипы.",
            ),
            Setting(
                "clip.save_hotkey",
                "Клавиша сохранения момента",
                "choice",
                "Сохраняет последние секунды игры в клип. Работает во время матча, пока игра "
                "на переднем плане.",
                choices=(("none", "нет"), *((k, k) for k in SAVE_HOTKEYS)),
            ),
            Setting(
                "session.notify",
                "Уведомления",
                "bool",
                "Уведомление Windows после матча (сколько клипов и каких) и когда клип "
                "сохранён по кнопке.",
            ),
            Setting(
                "session.dry_run",
                "Пробный прогон",
                "bool",
                "Только писать в журнал, какие клипы были бы сохранены.",
                advanced=True,
            ),
            Setting(
                "session.min_free_gb",
                "Предупреждать, если свободно меньше, ГБ",
                "float",
                minimum=0,
                advanced=True,
            ),
            Setting(
                "app.language",
                "Язык",
                "choice",
                "Язык страниц, уведомлений и меню в трее. Меню трея меняется после перезапуска.",
                choices=(("auto", "как в Windows"), ("ru", "русский"), ("en", "English")),
            ),
            Setting(
                "app.developer",
                "Режим разработчика",
                "bool",
                "Показывает, что видит детектор, все настройки и config.toml целиком. Нужен "
                "для подстройки детектора.",
            ),
        ),
    ),
    Section(
        "Клипы",
        (
            Setting("clip.output_dir", "Папка клипов", "path"),
            Setting("clip.pre_roll_s", "Секунд до события", "float", minimum=0),
            Setting("clip.post_roll_s", "Секунд после события", "float", minimum=0),
            Setting(
                "clip.hotkey_s",
                "Клип по кнопке, секунд до нажатия",
                "float",
                "Сколько видео до нажатия клавиши сохранения попадает в клип.",
                minimum=1,
                maximum=85,
            ),
            Setting(
                "clip.share_caption",
                "Подпись к клипу при копировании",
                "text",
                "Кнопки «Для Discord» и «Копировать» кладут в буфер обмена вместе с файлом и "
                "этот текст. Пусто — без подписи.",
                allow_empty=True,
            ),
            Setting(
                "clip.keys",
                "Схема клавиш и мыши",
                "bool",
                "Во время матча, пока игра на переднем плане, запоминать нажатия "
                "игровых клавиш и кнопок мыши (без перехвата, только для клипов). Схема видна "
                "поверх клипа в плеере и на копии «Для Discord». Включается после перезапуска.",
            ),
            Setting(
                "clip.keys_on_clip",
                "Схема в самом файле клипа",
                "bool",
                "Когда клипы сжимаются после игры, накладывать схему клавиш прямо в видео: "
                "она будет видна в любом плеере и при отправке файла. Без сжатия (нет "
                "видеокарты или «не сжимать») схема в файл не попадает.",
            ),
            Setting(
                "clip.keys_position",
                "Где схема на видео",
                "choice",
                choices=(
                    ("middle-left", "слева посередине"),
                    ("middle-right", "справа посередине"),
                    ("bottom-left", "слева внизу"),
                    ("bottom-right", "справа внизу"),
                    ("top-left", "слева вверху"),
                    ("top-right", "справа вверху"),
                ),
            ),
            Setting(
                "clip.merge_gap_s",
                "Склеивать события ближе, с",
                "float",
                "Событие меньше чем через столько секунд после предыдущего попадает в его клип.",
                minimum=0,
                advanced=True,
            ),
            Setting(
                "clip.live_chain_s",
                "Длина цепочки событий, с",
                "float",
                "Предел склейки от первого события: до + это + после должно влезать в "
                "буфер записи (90 с).",
                minimum=0,
                advanced=True,
            ),
            Setting(
                "clip.filename",
                "Имя файла клипа",
                "text",
                "Подстановки: {date} {time} {event} {count} {events} {score}.",
                advanced=True,
            ),
            Setting(
                "clip.encode.codec",
                "Сжатие клипов",
                "choice",
                "После выхода из игры большие клипы и клипы со схемой клавиш пережимаются на "
                "видеокарте. «Авто» берёт лучший "
                "кодек, который есть у видеокарты: AV1 на NVIDIA RTX 40, иначе HEVC или H.264 "
                "(NVIDIA, AMD, Intel).",
                choices=(
                    ("auto", "Авто, по видеокарте"),
                    ("av1_nvenc", "AV1 (меньше всего)"),
                    ("hevc_nvenc", "HEVC"),
                    ("h264_nvenc", "H.264"),
                    ("copy", "не сжимать"),
                ),
            ),
            Setting(
                "clip.encode.cq",
                "Качество сжатия (cq)",
                "int",
                "Больше — меньше файл и хуже картинка. 34: ~6 раз меньше, на глаз без потерь. "
                "Шкала AV1: для HEVC и H.264 значение пересчитывается к тому же качеству.",
                minimum=1,
                maximum=51,
            ),
        ),
    ),
    Section(
        "Хранение",
        (
            Setting(
                "scoring.keep_min_score",
                "Клипы ниже стольки очков…",
                "float",
                "0 — хранить все. Переименованные клипы не удаляются никогда.",
                minimum=0,
            ),
            Setting("scoring.keep_low_days", "…удалять через, дней", "float", minimum=0.01),
            Setting(
                "scoring.keep_max_gb",
                "Все клипы не больше, ГБ",
                "float",
                "0 — без предела; сверх него уходят самые слабые.",
                minimum=0,
            ),
        ),
    ),
    Section(
        "Запись",
        (
            Setting(
                "recording.codec",
                "Кодек",
                "choice",
                "Кодирует видеокарта NVIDIA, игре это почти ничего не стоит. HEVC — меньше "
                "файлы при том же качестве; H.264 — старые видеокарты; AV1 — RTX 40 и новее.",
                choices=(
                    ("hevc_nvenc", "HEVC (H.265)"),
                    ("h264_nvenc", "H.264"),
                    ("av1_nvenc", "AV1"),
                ),
            ),
            Setting(
                "recording.cq",
                "Качество (CQ)",
                "int",
                "Меньше — лучше и больше. 23 почти не отличить от игры; клипы потом всё "
                "равно сжимаются.",
                minimum=1,
                maximum=51,
            ),
            Setting("recording.fps", "Кадров в секунду", "int", minimum=24, maximum=240),
            Setting(
                "recording.audio",
                "Звук игры",
                "bool",
                "Только звук самой игры: Discord, музыка и микрофон в клип не попадают.",
            ),
            Setting(
                "recording.buffer_s",
                "Буфер, с",
                "float",
                "Сколько секунд игры держится на диске (кусками по секунде).",
                minimum=30,
                advanced=True,
            ),
        ),
        note="Нужна видеокарта NVIDIA; звук игры — с Windows 11 (на Windows 10 клипы без "
        "звука). Изменения — после перезапуска.",
    ),
    Section(
        "Захват",
        (
            Setting(
                "capture.fps",
                "Кадров в секунду детектора",
                "int",
                "Пороги подобраны под 30.",
                minimum=1,
                maximum=240,
                advanced=True,
            ),
        ),
    ),
)

SETTINGS = {s.key: s for section in SECTIONS for s in section.settings}


def _defaults() -> AppConfig:
    return AppConfig.model_validate({"clip": {"output_dir": "clips"}})


def _get(obj: Any, key: str) -> Any:
    for part in key.split("."):
        if isinstance(obj, dict):
            if part not in obj:
                return None
            obj = obj[part]
        else:
            obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def _plain(value: Any) -> Any:
    """A value as the page shows it: paths as text."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


def read_settings(path: Path) -> dict[str, Any]:
    """The page's form: each field with the file's value (or the default) and its text."""
    text = read_config_text(path)
    try:
        doc = tomlkit.parse(text).unwrap()
    except TOMLKitError:
        doc = {}
    drop_retired(doc)  # an earlier version's file: its values under today's names
    defaults = _defaults()
    sections = []
    for section in SECTIONS:
        items = []
        for s in section.settings:
            in_file = _get(doc, s.key)
            value = in_file if in_file is not None else _get(defaults, s.key)
            items.append(
                {
                    "key": s.key,
                    "label": s.label,
                    "kind": s.kind,
                    "help": s.help,
                    "choices": [list(c) for c in s.choices],
                    "min": s.minimum,
                    "max": s.maximum,
                    "advanced": s.advanced,
                    "value": _plain(value),
                    "default": _plain(_get(defaults, s.key)),
                }
            )
        sections.append({"title": section.title, "note": section.note, "items": items})
    return {"path": str(path), "sections": sections, "text": text}


def coerce(setting: Setting, value: Any) -> Any:
    """The TOML value for what the page sent, or SettingsError."""
    label = setting.label
    match setting.kind:
        case "bool":
            if not isinstance(value, bool):
                raise SettingsError(f"{label}: ожидается да/нет")
            return value
        case "int" | "float":
            if isinstance(value, bool):
                raise SettingsError(f"{label}: ожидается число")
            try:
                number = float(str(value).replace(",", ".").strip())
            except ValueError:
                raise SettingsError(f"{label}: «{value}» — не число") from None
            if not math.isfinite(number):
                raise SettingsError(f"{label}: «{value}» — не число")
            if setting.kind == "int":
                if number != int(number):
                    raise SettingsError(f"{label}: нужно целое число")
                number = int(number)
            if setting.minimum is not None and number < setting.minimum:
                raise SettingsError(f"{label}: не меньше {setting.minimum:g}")
            if setting.maximum is not None and number > setting.maximum:
                raise SettingsError(f"{label}: не больше {setting.maximum:g}")
            return number
        case "text" | "path":
            if not isinstance(value, str):
                raise SettingsError(f"{label}: ожидается текст")
            text = value.strip()
            if not text and not setting.allow_empty:
                raise SettingsError(f"{label}: не может быть пустым")
            return text
        case "choice":
            allowed = [c[0] for c in setting.choices]
            if value not in allowed:
                raise SettingsError(f"{label}: можно только {', '.join(map(repr, allowed))}")
            return value
    raise SettingsError(f"{label}: неизвестный тип {setting.kind}")


def _table(doc: Container | Table, parts: list[str]) -> Container | Table:
    node: Any = doc
    for part in parts:
        if part not in node:
            node[part] = tomlkit.table()
        node = node[part]
    return node  # type: ignore[no-any-return]


def apply_changes(text: str, changes: dict[str, Any]) -> str:
    """The file's text with `changes` (dotted key -> value from the page) written in."""
    try:
        doc = tomlkit.parse(text)
    except TOMLKitError as exc:
        raise SettingsError(f"config.toml не читается: {exc}") from None
    for key, raw in changes.items():
        setting = SETTINGS.get(key)
        if setting is None:
            raise SettingsError(f"неизвестная настройка {key}")
        value = coerce(setting, raw)
        *parents, name = key.split(".")
        _table(doc, parents)[name] = value
    return tomlkit.dumps(doc)


def check(text: str, base: Path) -> AppConfig:
    """The config this text makes, or SettingsError with the reasons, one per line."""
    try:
        return parse_config(text, base)
    except ConfigError as exc:
        cause = exc.__cause__
        errors = getattr(cause, "errors", None)
        if callable(errors):
            lines = [
                f"{'.'.join(str(p) for p in e['loc']) or 'config'}: {e['msg']}" for e in errors()
            ]
            raise SettingsError("\n".join(lines)) from None
        raise SettingsError(str(exc)) from None


def save_text(path: Path, text: str) -> AppConfig:
    """Write `text` as the config if it validates; the old file goes to `config.toml.bak`."""
    config = check(text, path.parent.resolve())
    old = path.read_bytes() if path.exists() else None
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    if old is not None:
        path.with_name(path.name + ".bak").write_bytes(old)
    tmp.replace(path)
    return config


def save_changes(path: Path, changes: dict[str, Any]) -> AppConfig:
    return save_text(path, apply_changes(read_config_text(path), changes))
