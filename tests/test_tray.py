from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from finals_clipper import __main__ as cli
from finals_clipper import autostart
from finals_clipper.config import AppConfig
from finals_clipper.filelock import FileLock
from finals_clipper.tray import COLORS, make_icon, tray_state


def payload(session: tuple[str, str], game: tuple[str, str] = ("off", "не запущена")) -> Any:
    return {
        "checks": [
            {"key": "game", "level": game[0], "summary": game[1]},
            {"key": "session", "level": session[0], "summary": session[1]},
        ]
    }


@pytest.mark.parametrize(
    ("session", "game", "state"),
    [
        (("ok", "ждёт игру"), ("off", "не запущена"), "idle"),
        (("ok", "ждёт матч"), ("ok", "запущена, 2560×1440"), "game"),
        (("ok", "матч идёт, буфер включён; клипов: 2"), ("ok", "запущена"), "clipping"),
        (("ok", "пишет матч 12:01"), ("ok", "запущена"), "clipping"),
        (("warn", "OBS не готов"), ("ok", "запущена"), "attention"),
    ],
)
def test_the_icon_follows_the_session(
    session: tuple[str, str], game: tuple[str, str], state: str
) -> None:
    got, tip = tray_state(payload(session, game))
    assert got == state and tip == f"Finals Clipper: {session[1]}"
    assert make_icon(got).getpixel((50, 46)) == (*COLORS[state], 255)  # the dot


def test_a_long_tooltip_is_cut_to_what_windows_shows() -> None:
    _, tip = tray_state(payload(("warn", "x" * 300)))
    assert len(tip) == 120 and tip.endswith("…")


def test_one_lock_holder_and_others_read_its_address(tmp_path: Path) -> None:
    script = (
        "import sys, time\nfrom pathlib import Path\nfrom finals_clipper.filelock import FileLock\n"
        "lock = FileLock(Path(sys.argv[1]))\nprint(lock.acquire(), flush=True)\n"
        "lock.write('http://127.0.0.1:5000')\nprint('written', flush=True)\ntime.sleep(3)\n"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path / "app.lock")],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert other.stdout is not None and other.stdout.readline().strip() == "True"
    assert other.stdout.readline().strip() == "written"
    try:
        mine = FileLock(tmp_path / "app.lock")
        assert not mine.acquire()
        assert mine.read() == "http://127.0.0.1:5000"
    finally:
        other.wait()
    with FileLock(tmp_path / "app.lock") as got:
        assert got  # the other process ended: its lock went with it


def test_a_second_app_opens_the_first_ones_page(tmp_path: Path, monkeypatch: Any) -> None:
    config = AppConfig.model_validate(
        {
            "clip": {"output_dir": str(tmp_path / "clips")},
            "session": {"enabled": True, "log_file": str(tmp_path / "logs" / "session.log")},
        }
    )
    first = FileLock(tmp_path / "logs" / cli.APP_LOCK)
    assert first.acquire()
    first.write("http://127.0.0.1:5000")
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    assert cli.run_app(tmp_path / "config.toml", config, dirs=[], open_path="/records") == 1
    assert opened == ["http://127.0.0.1:5000/records"]
    first.release()


def test_autostart_shortcut_runs_the_tray_without_a_console(tmp_path: Path) -> None:
    seen: dict[str, str] = {}

    def run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
        seen.update({k: v for k, v in env.items() if k.startswith("FC_")})
        Path(env["FC_LINK"]).write_bytes(b"lnk")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    config = tmp_path / "my config" / "config.toml"
    assert not autostart.is_enabled(tmp_path)
    link = autostart.enable(config, folder=tmp_path, run=run)
    assert link == tmp_path / "Finals Clipper.lnk" and autostart.is_enabled(tmp_path)
    assert seen["FC_ARGS"].endswith(f'--config "{config.resolve()}" tray')
    assert seen["FC_DIR"] == str(config.resolve().parent)
    if (Path(sys.executable).parent / "pythonw.exe").is_file():
        assert seen["FC_TARGET"].endswith("pythonw.exe")
    assert autostart.disable(tmp_path) and not autostart.is_enabled(tmp_path)
    assert not autostart.disable(tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shortcuts")
def test_a_real_shortcut_points_at_the_app(tmp_path: Path) -> None:
    link = autostart.enable(tmp_path / "config.toml", folder=tmp_path)
    read = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:L); "
        "$s.TargetPath; $s.Arguments; $s.WorkingDirectory"
    )
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", read],
        capture_output=True, text=True, check=True, env={**os.environ, "L": str(link)},
    ).stdout.splitlines()  # fmt: skip
    assert out[0].lower().endswith(("pythonw.exe", "python.exe"))
    assert out[1].startswith("-m finals_clipper --config") and out[1].endswith("tray")
    assert out[2] == str(tmp_path)
