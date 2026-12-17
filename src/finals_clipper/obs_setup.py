"""Setting OBS up for the clipper, for a player who has only installed it.

What the clipper needs from OBS (and `inspect` checks):

* a profile (`[obs.process] profile`) with advanced output, a replay buffer long enough for
  a live clip, mkv recordings and a hardware encoder with a keyframe every second (clips
  are cut on keyframes);
* a scene collection (`[obs.process] collection`) whose scene shows a Game Capture of the
  game, found by its exe: the game scrambles its window title;
* the WebSocket server on, at the configured port, with a password the clipper knows
  (the user variable `[obs] password_env`);
* OBS's "save replay" hotkey on `[obs] save_hotkey` (if set): the player saves a moment
  with it, and OBS reads the key, not the clipper.

`apply` makes what is missing by writing OBS's own settings files, with OBS closed (it
rewrites them when it exits), after a backup of everything it touches. A profile and a
scene collection that are already there are adjusted, not replaced; others are left alone,
and OBS's own start-up profile is not changed: the clipper starts OBS with its own.
The password stays in OBS's file and in the user variable, and is never shown or logged.
"""

from __future__ import annotations

import configparser
import io
import json
import logging
import os
import re
import secrets
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from finals_clipper.config import SAVE_HOTKEYS
from finals_clipper.i18n import tr

if TYPE_CHECKING:
    from collections.abc import Callable

    from finals_clipper.config import AppConfig

log = logging.getLogger(__name__)

GAME_EXE = "Discovery-d.exe"
# Game Capture's window: "title:class:exe". Matched by exe (priority 2), since the game
# scrambles its title with invisible characters on every start.
GAME_WINDOW = f"THE FINALS::{GAME_EXE}"
WINDOW_PRIORITY_EXE = 2
CAPTURE_NAME = "Захват игры"
SCENE_NAME = "Сцена"
BUFFER_S = 90  # pre_roll + live_chain + post_roll must fit (see [clip] live_chain_s)
# A keyframe every 2 s: clips start on one (a stream copy), so up to 2 s earlier than asked;
# every 1 s made the buffer ~30 % bigger, and each save of it heavier on the disk mid-game.
KEYFRAME_S = 2
# The buffer's quality: clips are re-encoded after the game (AV1 cq 34), so 23 is plenty, and
# half the size of 20 (a save of 90 s at 1440p60: ~0.7 GB instead of ~1.5 GB).
RECORD_CQP = 23
NO_WINDOW = 0x08000000


# --- OBS's files ----------------------------------------------------------------------------


def default_root() -> Path:
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "obs-studio" if appdata else Path.home() / ".config" / "obs-studio"


def read_ini(path: Path) -> configparser.ConfigParser:
    ini = configparser.ConfigParser(interpolation=None, strict=False)
    ini.optionxform = str  # type: ignore[assignment,method-assign]  # OBS keys are case-sensitive
    if path.is_file():
        ini.read(path, encoding="utf-8-sig")
    return ini


def write_ini(path: Path, ini: configparser.ConfigParser) -> None:
    buf = io.StringIO()
    ini.write(buf, space_around_delimiters=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(buf.getvalue(), encoding="utf-8-sig")  # as OBS writes them


def set_values(ini: configparser.ConfigParser, section: str, values: dict[str, str]) -> None:
    if not ini.has_section(section):
        ini.add_section(section)
    for key, value in values.items():
        ini.set(section, key, value)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def hotkey_keys(ini: configparser.ConfigParser) -> list[str]:
    """OBS key names bound to "save replay" in a profile."""
    try:
        data = json.loads(ini.get("Hotkeys", "ReplayBuffer", fallback="") or "{}")
        return [str(b.get("key")) for b in data.get("ReplayBuffer.Save", []) if isinstance(b, dict)]
    except (ValueError, AttributeError):
        return []


def bind_hotkey(ini: configparser.ConfigParser, key: str) -> bool:
    """Add `key` (an OBS key name, no modifiers) to "save replay"; False if it was there."""
    try:
        data = json.loads(ini.get("Hotkeys", "ReplayBuffer", fallback="") or "{}")
        if not isinstance(data, dict):
            data = {}
    except ValueError:
        data = {}
    bindings = [b for b in data.get("ReplayBuffer.Save", []) if isinstance(b, dict)]
    if any(b.get("key") == key and not _modified(b) for b in bindings):
        return False
    data["ReplayBuffer.Save"] = [*bindings, {"key": key}]
    set_values(ini, "Hotkeys", {"ReplayBuffer": json.dumps(data, separators=(",", ":"))})
    return True


def _modified(binding: dict[str, Any]) -> bool:
    return any(binding.get(m) for m in ("shift", "control", "alt", "command"))


def websocket_file(root: Path) -> Path:
    return root / "plugin_config" / "obs-websocket" / "config.json"


# --- this machine ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Machine:
    """What the new profile is made for."""

    width: int = 1920
    height: int = 1080
    gpu: str = ""  # the video adapters' names, joined
    obs_version: tuple[int, ...] = ()

    @property
    def vendor(self) -> str:
        names = self.gpu.lower()
        for vendor, marks in (
            ("nvidia", ("nvidia",)),
            ("amd", ("amd", "radeon")),
            ("intel", ("intel",)),
        ):
            if any(m in names for m in marks):
                return vendor
        return ""


def screen_size() -> tuple[int, int]:
    """The primary monitor's real resolution (not the DPI-scaled one)."""
    if sys.platform != "win32":
        return 1920, 1080
    import ctypes

    devmode = ctypes.create_string_buffer(220)  # DEVMODEW
    ctypes.memmove(ctypes.addressof(devmode) + 68, ctypes.byref(ctypes.c_ushort(220)), 2)
    if not ctypes.windll.user32.EnumDisplaySettingsW(None, -1, devmode):  # ENUM_CURRENT_SETTINGS
        return 1920, 1080
    width = int.from_bytes(devmode.raw[172:176], "little")
    height = int.from_bytes(devmode.raw[176:180], "little")
    return (width, height) if width > 0 and height > 0 else (1920, 1080)


# Older OBS keeps the WebSocket's settings elsewhere (global.ini) and has no user.ini: the
# set-up below was made and checked for 31 and later (live on 33).
MIN_OBS = (31, 0)


def too_old(version: tuple[int, ...]) -> str:
    shown = ".".join(str(v) for v in version)
    return f"OBS {shown} устарел: нужен OBS 31 или новее, обновите его с obsproject.com"


def gpu_names() -> list[str]:
    """The display adapters' names (Windows), e.g. "NVIDIA GeForce RTX 4070"."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    class DisplayDevice(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("DeviceName", wintypes.WCHAR * 32),
            ("DeviceString", wintypes.WCHAR * 128),
            ("StateFlags", wintypes.DWORD),
            ("DeviceID", wintypes.WCHAR * 128),
            ("DeviceKey", wintypes.WCHAR * 128),
        ]

    names: list[str] = []
    for i in range(32):
        device = DisplayDevice()
        device.cb = ctypes.sizeof(device)
        if not ctypes.windll.user32.EnumDisplayDevicesW(None, i, ctypes.byref(device), 0):
            break
        name = device.DeviceString.strip()
        if name and name not in names:
            names.append(name)
    return names


def file_version(path: Path) -> tuple[int, ...]:
    """A Windows exe's version from its version resource, e.g. (33, 0, 3); () if none."""
    if sys.platform != "win32" or not path.is_file():
        return ()
    import ctypes
    from ctypes import wintypes

    api = ctypes.windll.version
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return ()
    data = ctypes.create_string_buffer(size)
    if not api.GetFileVersionInfoW(str(path), 0, size, data):
        return ()
    info, length = ctypes.c_void_p(), wintypes.UINT()
    if api.VerQueryValueW(data, "\\", ctypes.byref(info), ctypes.byref(length)) and (
        info.value and length.value >= 52
    ):
        fixed = (wintypes.DWORD * 13).from_address(info.value)  # VS_FIXEDFILEINFO
        ms, ls = fixed[4], fixed[5]  # dwProductVersionMS / LS
        numbers = (ms >> 16, ms & 0xFFFF, ls >> 16)
        if any(numbers):
            return numbers
    # OBS leaves the numbers 0 and writes the version as text: "33.0.3".
    if (
        not api.VerQueryValueW(
            data, "\\VarFileInfo\\Translation", ctypes.byref(info), ctypes.byref(length)
        )
        or length.value < 4
        or not info.value
    ):
        return ()
    lang = (wintypes.WORD * 2).from_address(info.value)
    key = f"\\StringFileInfo\\{lang[0]:04x}{lang[1]:04x}\\ProductVersion"
    if not api.VerQueryValueW(data, key, ctypes.byref(info), ctypes.byref(length)):
        return ()
    if not info.value or not length.value:
        return ()
    text = ctypes.wstring_at(info.value, length.value).rstrip("\0")
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


def probe_machine(exe: Path | None) -> Machine:
    width, height = screen_size()
    try:
        gpu = "; ".join(gpu_names())
    except OSError:
        gpu = ""
    try:
        version = file_version(exe) if exe is not None else ()
    except OSError:
        version = ()
    return Machine(width, height, gpu, version)


def find_obs_exe(configured: Path) -> Path | None:
    """obs64.exe: where the config says, else where OBS's installer says it put it."""
    if configured.is_file():
        return configured
    candidates = [Path("C:/Program Files/obs-studio/bin/64bit/obs64.exe")]
    if sys.platform == "win32":
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\OBS Studio") as key:
                    folder, _ = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            candidates.insert(0, Path(folder) / "bin" / "64bit" / "obs64.exe")
        try:  # OBS from Steam, in Steam's own library
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                steam, _ = winreg.QueryValueEx(key, "SteamPath")
            candidates.append(
                Path(steam) / "steamapps" / "common" / "OBS Studio" / "bin" / "64bit" / "obs64.exe"
            )
        except OSError:
            pass
    return next((p for p in candidates if p.is_file()), None)


def record_encoder(machine: Machine) -> tuple[str, dict[str, Any]]:
    """The recording encoder for this GPU: its OBS id and settings (CQP, 2 s keyframes)."""
    vendor = machine.vendor
    if vendor == "nvidia":
        new_nvenc = machine.obs_version >= (30, 2) or not machine.obs_version
        encoder = "obs_nvenc_h264_tex" if new_nvenc else "jim_nvenc"
        return encoder, {
            "rate_control": "CQP", "cqp": RECORD_CQP, "keyint_sec": KEYFRAME_S,
            "preset2": "p5", "profile": "high",
        }  # fmt: skip
    if vendor == "amd":
        return "h264_texture_amf", {
            "rate_control": "CQP", "cqp": RECORD_CQP, "keyint_sec": KEYFRAME_S,
            "preset": "quality", "profile": "high",
        }  # fmt: skip
    if vendor == "intel":
        return "obs_qsv11_v2", {
            "rate_control": "CQP", "cqp": RECORD_CQP, "keyint_sec": KEYFRAME_S, "profile": "high",
        }  # fmt: skip
    return "obs_x264", {
        "rate_control": "CRF",
        "crf": 20,
        "keyint_sec": KEYFRAME_S,
        "preset": "veryfast",
    }


def buffer_mb(machine: Machine) -> int:
    """Replay buffer memory cap, a ceiling over 90 s of CQP 23 (~0.7 GB at 1440p60)."""
    pixels = machine.width * machine.height
    return 1500 if pixels <= 2560 * 1440 else 3000


# --- what is missing ------------------------------------------------------------------------


@dataclass(slots=True)
class SetupState:
    root: Path
    exe: Path | None
    problems: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return self.exe is not None and not self.problems

    def payload(self) -> dict[str, Any]:
        return {
            "installed": self.exe is not None,
            "exe": str(self.exe) if self.exe else None,
            "ready": self.ready,
            "problems": self.problems,
            "running": bool(obs_running()),
        }


def obs_running() -> list[int]:
    from finals_clipper.obs_launcher import obs_pids

    return obs_pids()


def _game_captures(collection: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in collection.get("sources", []) if s.get("id") == "game_capture"]


def _finds_game(source: dict[str, Any]) -> bool:
    settings = source.get("settings") or {}
    window = str(settings.get("window", ""))
    return (
        settings.get("capture_mode") == "window"
        and window.lower().endswith(":" + GAME_EXE.lower())
        and settings.get("priority") == WINDOW_PRIORITY_EXE
    )


def inspect(
    config: AppConfig,
    root: Path | None = None,
    *,
    find_exe: Callable[[Path], Path | None] | None = None,
) -> SetupState:
    """What OBS still lacks for the clipper, in words for the page."""
    root = root or default_root()
    proc = config.obs.process
    state = SetupState(root, (find_exe or find_obs_exe)(proc.exe))
    problems = state.problems
    if state.exe is None:
        problems.append("OBS не установлен")
        return state
    version = file_version(state.exe)
    if version and version < MIN_OBS:
        problems.append(too_old(version))
        return state
    basic = root / "basic" / "profiles" / proc.profile / "basic.ini"
    if not basic.is_file():
        problems.append(f"нет профиля «{proc.profile}»")
    else:
        ini = read_ini(basic)
        if ini.get("Output", "Mode", fallback="") != "Advanced":
            problems.append(f"в профиле «{proc.profile}» простой режим вывода")
        if ini.get("AdvOut", "RecRB", fallback="false") != "true":
            problems.append(f"в профиле «{proc.profile}» выключен буфер повтора")
        elif int(ini.get("AdvOut", "RecRBTime", fallback="0") or 0) < BUFFER_S:
            problems.append(f"буфер повтора короче {BUFFER_S} с")
        key = config.obs.save_key
        if key and SAVE_HOTKEYS[key] not in hotkey_keys(ini):
            problems.append(f"сохранение по {key} не назначено в OBS")
    collection = read_json(root / "basic" / "scenes" / f"{proc.collection}.json")
    if collection is None:
        problems.append(f"нет коллекции сцен «{proc.collection}»")
    elif not any(_finds_game(s) for s in _game_captures(collection)):
        problems.append("нет захвата игры по её exe")
    ws = read_json(websocket_file(root))
    if ws is None or not ws.get("server_enabled"):
        problems.append("WebSocket-сервер выключен")
    else:
        if int(ws.get("server_port", 4455)) != config.obs.port:
            problems.append(
                f"WebSocket на порту {ws.get('server_port')}, а в настройках {config.obs.port}"
            )
        password = str(ws.get("server_password") or "")
        if ws.get("auth_required") and password != os.environ.get(config.obs.password_env, ""):
            problems.append("клиппер не знает пароль WebSocket")
    return state


# --- making it ------------------------------------------------------------------------------


class SetupError(Exception):
    pass


def _backup(root: Path, now: datetime, paths: list[Path]) -> Path | None:
    existing = [p for p in paths if p.exists()]
    if not existing:
        return None
    backup = root / f"finals-clipper-backup-{now:%Y%m%d-%H%M%S}"
    for path in existing:
        target = backup / path.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            shutil.copytree(path, target, dirs_exist_ok=True)
        else:
            shutil.copy2(path, target)
    return backup


def _profile(
    root: Path, name: str, machine: Machine, rec_dir: Path, hotkey: str | None, done: list[str]
) -> None:
    folder = root / "basic" / "profiles" / name
    basic_path = folder / "basic.ini"
    new = not basic_path.is_file()
    ini = read_ini(basic_path)
    encoder, encoder_settings = record_encoder(machine)
    set_values(ini, "General", {"Name": name})
    set_values(ini, "Output", {"Mode": "Advanced"})
    adv = {
        "RecType": "Standard",
        "RecRB": "true",
        "RecRBTime": str(max(BUFFER_S, int(ini.get("AdvOut", "RecRBTime", fallback="0") or 0))),
        "RecRBSize": str(
            max(buffer_mb(machine), int(ini.get("AdvOut", "RecRBSize", fallback="0") or 0))
        ),
        "RecTracks": ini.get("AdvOut", "RecTracks", fallback="1"),
    }
    if new or not ini.get("AdvOut", "RecFilePath", fallback=""):
        adv["RecFilePath"] = rec_dir.as_posix()
    if new or not ini.get("AdvOut", "RecFormat2", fallback=""):
        adv["RecFormat2"] = "mkv"  # survives a crash, unlike mp4
    if new or ini.get("AdvOut", "RecEncoder", fallback="none") in ("", "none"):
        adv["RecEncoder"] = encoder
        adv["RecUseRescale"] = "false"
    set_values(ini, "AdvOut", adv)
    if new:
        set_values(
            ini,
            "Video",
            {
                "BaseCX": str(machine.width), "BaseCY": str(machine.height),
                "OutputCX": str(machine.width), "OutputCY": str(machine.height),
                "FPSType": "0", "FPSCommon": "60",
            },
        )  # fmt: skip
    set_values(ini, "Video", {"AutoRemux": "false"})
    bound = hotkey is not None and bind_hotkey(ini, SAVE_HOTKEYS[hotkey])
    write_ini(basic_path, ini)
    enc_path = folder / "recordEncoder.json"
    current = read_json(enc_path) if not new else None
    if current is None or adv.get("RecEncoder"):
        current = encoder_settings
    elif int(current.get("keyint_sec", 0) or 0) not in range(1, 3):
        current["keyint_sec"] = KEYFRAME_S  # clips are cut on keyframes
    enc_path.write_text(json.dumps(current), encoding="utf-8")
    if new:
        done.append(
            f"профиль «{name}»: {machine.width}×{machine.height} 60 к/с, запись mkv в {rec_dir}, "
            f"{adv['RecEncoder']}, буфер повтора {BUFFER_S} с"
        )
    else:
        done.append(f"профиль «{name}»: буфер повтора {adv['RecRBTime']} с, расширенный вывод")
    if bound:
        done.append(f"сохранение момента по {hotkey}: клавишу читает OBS")


def _capture_source(machine: Machine) -> dict[str, Any]:
    return {
        "id": "game_capture",
        "versioned_id": "game_capture",
        "name": tr(CAPTURE_NAME),
        "uuid": str(uuid.uuid4()),
        "enabled": True,
        "settings": {
            "capture_mode": "window",
            "window": GAME_WINDOW,
            "priority": WINDOW_PRIORITY_EXE,
            "capture_audio": True,  # the game's sound only, not the microphone or Discord
        },
    }


def _scene_item(source: dict[str, Any], machine: Machine, item_id: int) -> dict[str, Any]:
    return {
        "name": source["name"],
        "source_uuid": source["uuid"],
        "visible": True,
        "locked": True,
        "pos": {"x": 0.0, "y": 0.0},
        "scale": {"x": 1.0, "y": 1.0},
        "align": 5,
        "bounds_type": 2,  # scale to fit the canvas, whatever the game's resolution
        "bounds_align": 0,
        "bounds": {"x": float(machine.width), "y": float(machine.height)},
        "id": item_id,
    }


def _collection(root: Path, name: str, machine: Machine, done: list[str]) -> None:
    path = root / "basic" / "scenes" / f"{name}.json"
    data = read_json(path)
    if data is None:
        capture = _capture_source(machine)
        scene: dict[str, Any] | None = {
            "id": "scene",
            "versioned_id": "scene",
            "name": tr(SCENE_NAME),
            "uuid": str(uuid.uuid4()),
            "enabled": True,
            "settings": {
                "id_counter": 1,
                "custom_size": False,
                "items": [_scene_item(capture, machine, 1)],
            },
        }
        data = {
            "name": name,
            "current_scene": tr(SCENE_NAME),
            "current_program_scene": tr(SCENE_NAME),
            "scene_order": [{"name": tr(SCENE_NAME)}],
            "sources": [capture, scene],
            "groups": [],
            "transitions": [],
        }
        done.append(f"коллекция сцен «{name}»: сцена с захватом игры ({GAME_EXE})")
    else:
        captures = _game_captures(data)
        if captures:
            for source in captures:
                found: dict[str, Any] = source.setdefault("settings", {})
                if not str(found.get("window", "")).lower().endswith(":" + GAME_EXE.lower()):
                    found["capture_mode"] = "window"
                    found["window"] = GAME_WINDOW
                found["priority"] = WINDOW_PRIORITY_EXE
            done.append(f"коллекция сцен «{name}»: захват игры ищет её по {GAME_EXE}")
        else:
            capture = _capture_source(machine)
            data.setdefault("sources", []).append(capture)
            current = data.get("current_scene")
            scenes: list[dict[str, Any]] = [s for s in data["sources"] if s.get("id") == "scene"]
            scene = next((s for s in scenes if s.get("name") == current), None)
            scene = scene or (scenes[0] if scenes else None)
            if scene is None:
                raise SetupError(f"в коллекции «{name}» нет сцен: добавьте сцену в OBS")
            settings: dict[str, Any] = scene.setdefault("settings", {})
            items: list[dict[str, Any]] = settings.setdefault("items", [])
            item_id = int(settings.get("id_counter", len(items))) + 1
            settings["id_counter"] = item_id
            items.append(_scene_item(capture, machine, item_id))
            done.append(
                f"коллекция сцен «{name}»: в сцену «{scene.get('name')}» добавлен захват игры"
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=4), encoding="utf-8")


def _websocket(
    root: Path, port: int, env_name: str, set_password: Callable[[str, str], None], done: list[str]
) -> None:
    path = websocket_file(root)
    ws = read_json(path) or {}
    if ws.get("server_enabled") and ws.get("auth_required") is False:
        # The player runs it without a password on purpose (other tools connect that way):
        # left so. The clipper connects without one too.
        ws.update({"server_port": port, "first_load": False})
        path.write_text(json.dumps(ws, indent=4), encoding="utf-8")
        done.append(f"WebSocket: на порту {port}, без пароля, как и был")
        return
    password = str(ws.get("server_password") or "")
    if not password:
        password = secrets.token_urlsafe(18)
    ws.update(
        {
            "server_enabled": True,
            "server_port": port,
            "auth_required": True,
            "server_password": password,
            "first_load": False,
            "alerts_enabled": bool(ws.get("alerts_enabled", False)),
        }
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ws, indent=4), encoding="utf-8")
    if os.environ.get(env_name) != password:
        set_password(env_name, password)
    done.append(f"WebSocket: включён на порту {port}, пароль сохранён в переменной {env_name}")


def _first_run(root: Path, done: list[str]) -> None:
    """An OBS never started yet: skip its auto-configuration wizard (the clipper set it up)."""
    user_ini = root / "user.ini"
    if user_ini.exists() or (root / "global.ini").exists():
        return
    ini = read_ini(user_ini)
    set_values(ini, "General", {"FirstRun": "true"})
    write_ini(user_ini, ini)
    done.append("первый запуск OBS: без мастера автонастройки")


@dataclass(frozen=True, slots=True)
class SetupResult:
    done: list[str]
    backup: Path | None
    exe: Path


def apply(
    config: AppConfig,
    root: Path | None = None,
    *,
    rec_dir: Path,
    machine: Machine | None = None,
    set_password: Callable[[str, str], None] | None = None,
    find_exe: Callable[[Path], Path | None] | None = None,
    running: Callable[[], list[int]] | None = None,
    now: datetime | None = None,
) -> SetupResult:
    """Make what `inspect` finds missing. OBS must be closed."""
    root = root or default_root()
    exe = (find_exe or find_obs_exe)(config.obs.process.exe)
    if exe is None:
        raise SetupError("OBS не установлен: скачайте его с obsproject.com и установите")
    if (running or obs_running)():
        raise SetupError("OBS запущен: закройте его (Файл → Выход) и нажмите ещё раз")
    if set_password is None:
        from finals_clipper.userenv import set_user_var

        def set_password(name: str, value: str) -> None:
            set_user_var(name, value)

    machine = machine or probe_machine(exe)
    if machine.obs_version and machine.obs_version < MIN_OBS:
        raise SetupError(too_old(machine.obs_version))
    proc = config.obs.process
    touched = [
        root / "user.ini",
        root / "basic" / "profiles" / proc.profile,
        root / "basic" / "scenes" / f"{proc.collection}.json",
        websocket_file(root),
    ]
    backup = _backup(root, now or datetime.now(), touched)
    done: list[str] = []
    _first_run(root, done)
    rec_dir.mkdir(parents=True, exist_ok=True)
    _profile(root, proc.profile, machine, rec_dir, config.obs.save_key, done)
    _collection(root, proc.collection, machine, done)
    _websocket(root, config.obs.port, config.obs.password_env, set_password, done)
    log.info("OBS set up (%s); backup: %s", "; ".join(done), backup)
    return SetupResult(done, backup, exe)
