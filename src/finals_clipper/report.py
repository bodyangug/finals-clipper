"""A problem report: one zip a player sends the developer when something does not work.

It holds the log, the config, what the app's checks say and what the machine is (Windows,
screen, video card, OBS). Never a password: the OBS one lives in an environment variable
and its value is blanked wherever it would show; the user's home folder is written as
%USERPROFILE%, so the zip does not carry their Windows name.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import sys
import zipfile
from datetime import datetime
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

log = logging.getLogger(__name__)

LOG_TAIL_BYTES = 4_000_000  # of each log: the last hours are what matter
HIDDEN = "<скрыто>"


def app_version() -> str:
    try:
        return metadata.version("finals-clipper")
    except metadata.PackageNotFoundError:
        return "unknown"


def scrub(text: str, secrets: Iterable[str], home: Path | None = None) -> str:
    """`text` without the secrets' values and with the home folder as %USERPROFILE%."""
    for secret in secrets:
        if len(secret) >= 4:  # a value this short would blank ordinary words
            text = text.replace(secret, HIDDEN)
    if home is not None:
        for form in {str(home), home.as_posix(), str(home).replace("\\", "\\\\")}:
            if len(form) > 3:
                text = _replace_ci(text, form, "%USERPROFILE%")
    return text


def _replace_ci(text: str, old: str, new: str) -> str:
    """`text` with `old` replaced in any letter case (Windows paths are case-insensitive)."""
    lower, needle = text.lower(), old.lower()
    out, at = [], 0
    while (found := lower.find(needle, at)) >= 0:
        out.append(text[at:found] + new)
        at = found + len(old)
    out.append(text[at:])
    return "".join(out)


def tail(path: Path, limit: int = LOG_TAIL_BYTES) -> str:
    """The end of a log, from a whole line on."""
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - limit))
        data = f.read()
    if size > limit:
        data = data[data.find(b"\n") + 1 :]
    return data.decode("utf-8", errors="replace")


def machine_info(obs_exe: Path | None = None) -> dict[str, Any]:
    """What the machine is; each part that fails to read is left out."""
    info: dict[str, Any] = {
        "app": app_version(),
        "exe": bool(getattr(sys, "frozen", False)),
        "python": sys.version.split()[0],
        "windows": platform.platform(),
        "made": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        from finals_clipper import obs_setup

        exe = obs_setup.find_obs_exe(obs_exe or Path("obs64.exe"))
        machine = obs_setup.probe_machine(exe)
        info.update(
            screen=f"{machine.width}x{machine.height}",
            gpu=machine.gpu,
            obs=".".join(map(str, machine.obs_version)) if machine.obs_version else None,
            obs_exe_found=exe is not None,
        )
    except Exception as exc:  # a report must come out whatever is broken
        info["machine_error"] = str(exc)
    return info


def build(
    folder: Path,
    *,
    config_path: Path,
    logs: Iterable[Path],
    status: Callable[[], dict[str, Any]] | None = None,
    obs_setup: Callable[[], dict[str, Any]] | None = None,
    secrets: Iterable[str] = (),
    machine: Callable[[], dict[str, Any]] = machine_info,
    home: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Write the report zip into `folder`; its path."""
    secrets = [s for s in secrets if s]
    home = home if home is not None else Path.home()
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"finals-clipper-report-{stamp}.zip"

    parts: dict[str, str] = {}
    errors: list[str] = []

    def add(name: str, read: Callable[[], str]) -> None:
        try:
            parts[name] = scrub(read(), secrets, home)
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    def as_json(fn: Callable[[], Any]) -> Callable[[], str]:
        return lambda: json.dumps(fn(), ensure_ascii=False, indent=2, default=str)

    add("machine.json", as_json(machine))
    add("config.toml", lambda: config_path.read_text(encoding="utf-8"))
    if status is not None:
        add("status.json", as_json(lambda: _status(status())))
    if obs_setup is not None:
        add("obs-setup.json", as_json(obs_setup))
    for path in logs:
        if path.is_file():
            add(f"logs/{path.name}", lambda p=path: tail(p))  # type: ignore[misc]
    if errors:
        parts["errors.txt"] = scrub("\n".join(errors), secrets, home)
    parts["README.txt"] = (
        "Отчёт Finals Clipper о проблеме. Внутри: журнал, настройки, проверки приложения и "
        "сведения о компьютере (Windows, экран, видеокарта, OBS). Паролей здесь нет, папка "
        "пользователя записана как %USERPROFILE%.\n"
    )
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in parts.items():
            zf.writestr(name, text)
    log.info("problem report written: %s", target)
    return target


def _status(payload: dict[str, Any]) -> dict[str, Any]:
    """The app's checks and live state; the clip list is only counted."""
    out = dict(payload)
    clips = out.pop("clips", None)
    if isinstance(clips, list):
        out["clips_count"] = len(clips)
    return out
