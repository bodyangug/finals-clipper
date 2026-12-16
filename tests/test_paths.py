from __future__ import annotations

import sys
from pathlib import Path

import pytest

from finals_clipper import config as config_module
from finals_clipper import paths
from finals_clipper.__main__ import main
from finals_clipper.config import ensure_config, load_config


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A user folder of its own, and a current folder with no config.toml."""
    user = tmp_path / "user"
    monkeypatch.setenv(paths.HOME_ENV, str(user))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_module, "default_clip_dir", lambda: tmp_path / "Videos" / "FC")
    return user


def test_the_config_is_the_projects_or_the_users(home: Path, tmp_path: Path) -> None:
    assert paths.default_config_path() == home / "config.toml"
    (tmp_path / "config.toml").write_text("")
    assert paths.default_config_path().resolve() == (tmp_path / "config.toml").resolve()


def test_the_exe_always_uses_the_users_folder(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.toml").write_text("")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert paths.default_config_path() == home / "config.toml"


def test_a_first_start_writes_a_working_config(home: Path, tmp_path: Path) -> None:
    path = home / "config.toml"
    assert ensure_config(path)
    assert not ensure_config(path)  # never overwritten
    config = load_config(path)
    assert config.clip.output_dir == tmp_path / "Videos" / "FC"
    assert config.review.recordings_dirs == []
    assert config.session.log_file == home.resolve() / "logs" / "session.log"
    templates = [t for rule in config.detection.values() for t in rule.templates]
    templates += [config.session.match_template, *config.player_state.own_row_templates.values()]
    assert len(templates) == 9
    for template in templates:  # the app's own copies: none are next to the new config
        assert template.is_file() and template.parent == paths.bundled_root() / "templates"


def test_a_template_next_to_the_config_wins(home: Path) -> None:
    path = home / "config.toml"
    ensure_config(path)
    mine = home / "templates" / "match_hud.png"
    mine.parent.mkdir()
    mine.write_bytes((paths.bundled_root() / "templates" / "match_hud.png").read_bytes())
    assert (
        load_config(path).session.match_template == home.resolve() / "templates" / "match_hud.png"
    )


def test_check_without_a_config_makes_one(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check"]) == 0
    assert (home / "config.toml").is_file()
    assert "elimination" in capsys.readouterr().out


def test_the_exe_starts_itself_with_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from finals_clipper import autostart

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    program, args, workdir = autostart.launch_command(tmp_path / "config.toml")
    assert program == Path(sys.executable)
    assert args == ["--config", str((tmp_path / "config.toml").resolve()), "tray"]
    assert workdir == tmp_path.resolve()


def test_ffmpeg_next_to_the_app(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from finals_clipper import media

    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(media.MediaError, match="next to the app"):
        media.find_tool("ffmpeg")
    exe = home / "ffmpeg" / "bin" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert media.find_tool("ffmpeg") == str(exe)


def test_the_exe_prefers_its_own_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from finals_clipper import media

    exe_dir = tmp_path / "FinalsClipper"
    own = exe_dir / "ffmpeg" / "ffprobe.exe"
    own.parent.mkdir(parents=True)
    own.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "FinalsClipper.exe"))
    monkeypatch.setattr("shutil.which", lambda name: "C:/elsewhere/ffprobe.exe")
    assert media.find_tool("ffprobe") == str(own)
