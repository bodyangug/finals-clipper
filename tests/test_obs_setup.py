from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest
from test_ui import write_config

from finals_clipper import obs_setup
from finals_clipper.config import load_config
from finals_clipper.obs_setup import Machine, SetupError, apply, inspect, read_ini, record_encoder

NVIDIA = Machine(2560, 1440, "NVIDIA GeForce RTX 4070", (33, 0, 3))


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """A config whose obs64.exe exists, an empty OBS folder, and a captured password store."""
    path = write_config(tmp_path)
    (tmp_path / "obs64.exe").write_bytes(b"")
    monkeypatch.delenv("OBS_WS_PASSWORD", raising=False)
    saved: dict[str, str] = {}

    def remember(name: str, value: str) -> None:
        saved[name] = value
        os.environ[name] = value  # as userenv.set_user_var does

    return {
        "config": load_config(path),
        "root": tmp_path / "obs-studio",
        "rec": tmp_path / "rec",
        "saved": saved,
        "remember": remember,
    }


def run(s: dict[str, object], **kw: object) -> obs_setup.SetupResult:
    return apply(
        s["config"],  # type: ignore[arg-type]
        s["root"],  # type: ignore[arg-type]
        rec_dir=s["rec"],  # type: ignore[arg-type]
        machine=kw.pop("machine", NVIDIA),  # type: ignore[arg-type]
        set_password=s["remember"],  # type: ignore[arg-type]
        now=datetime(2026, 12, 16, 15, 0, 0),
        **kw,  # type: ignore[arg-type]
    )


def test_a_fresh_obs_gets_everything(setup: dict[str, object]) -> None:
    root: Path = setup["root"]  # type: ignore[assignment]
    before = inspect(setup["config"], root)  # type: ignore[arg-type]
    assert not before.ready and len(before.problems) == 3  # profile, scenes, WebSocket
    result = run(setup)
    assert result.backup is None  # nothing was there to keep
    assert len(result.done) == 5  # first run, profile, hotkey, scenes, WebSocket

    basic = read_ini(root / "basic" / "profiles" / "FinalsClipper" / "basic.ini")
    assert basic.get("Output", "Mode") == "Advanced"
    assert basic.get("AdvOut", "RecRB") == "true" and basic.get("AdvOut", "RecRBTime") == "90"
    assert basic.get("AdvOut", "RecEncoder") == "obs_nvenc_h264_tex"
    assert basic.get("AdvOut", "RecFilePath") == (setup["rec"]).as_posix()  # type: ignore[attr-defined]
    assert basic.get("Video", "OutputCX") == "2560" and basic.get("Video", "AutoRemux") == "false"
    assert obs_setup.hotkey_keys(basic) == ["OBS_KEY_F8"]  # the format OBS 33 reads
    encoder = json.loads((root / "basic/profiles/FinalsClipper/recordEncoder.json").read_text())
    assert encoder["keyint_sec"] == 2 and encoder["rate_control"] == "CQP"

    scenes = json.loads((root / "basic/scenes/FinalsClipper.json").read_text(encoding="utf-8"))
    [capture] = [s for s in scenes["sources"] if s["id"] == "game_capture"]
    assert capture["settings"]["window"].endswith(":Discovery-d.exe")
    assert capture["settings"]["priority"] == 2
    [scene] = [s for s in scenes["sources"] if s["id"] == "scene"]
    assert scene["settings"]["items"][0]["source_uuid"] == capture["uuid"]

    ws = json.loads((root / "plugin_config/obs-websocket/config.json").read_text())
    assert ws["server_enabled"] and ws["auth_required"] and ws["server_port"] == 1
    assert len(ws["server_password"]) >= 20
    assert setup["saved"] == {"OBS_WS_PASSWORD": ws["server_password"]}
    assert read_ini(root / "user.ini").get("General", "FirstRun") == "true"  # no wizard
    assert inspect(setup["config"], root).ready  # type: ignore[arg-type]


def test_an_existing_setup_is_adjusted_not_replaced(setup: dict[str, object]) -> None:
    root: Path = setup["root"]  # type: ignore[assignment]
    profile = root / "basic" / "profiles" / "FinalsClipper"
    profile.mkdir(parents=True)
    (profile / "basic.ini").write_text(
        "[Output]\nMode=Simple\n[AdvOut]\nRecFilePath=D:/video\nRecEncoder=obs_x264\n"
        "RecRB=false\nRecRBTime=20\n[Video]\nBaseCX=1920\nBaseCY=1080\n[Hotkeys]\n"
        'ReplayBuffer={"ReplayBuffer.Save":[{"key":"OBS_KEY_F8","shift":true}]}\n',
        encoding="utf-8-sig",
    )
    (profile / "recordEncoder.json").write_text('{"rate_control": "CRF", "keyint_sec": 0}')
    scenes = root / "basic" / "scenes"
    scenes.mkdir(parents=True)
    other = {"id": "game_capture", "name": "Игра", "settings": {"capture_mode": "any_fullscreen"}}
    (scenes / "FinalsClipper.json").write_text(json.dumps({"name": "x", "sources": [other]}))
    ws_file = root / "plugin_config" / "obs-websocket" / "config.json"
    ws_file.parent.mkdir(parents=True)
    ws_file.write_text(
        '{"server_enabled": false, "server_password": "users-own", "server_port": 1}'
    )
    (root / "user.ini").write_text("[General]\nFirstRun=true\n")

    result = run(setup)
    assert result.backup == root / "finals-clipper-backup-20261216-150000"
    assert "RecRB=false" in (result.backup / "basic/profiles/FinalsClipper/basic.ini").read_text(
        encoding="utf-8-sig"
    )
    basic = read_ini(profile / "basic.ini")
    assert basic.get("Output", "Mode") == "Advanced" and basic.get("AdvOut", "RecRB") == "true"
    assert basic.get("AdvOut", "RecFilePath") == "D:/video"  # the user's choices stay
    assert basic.get("AdvOut", "RecEncoder") == "obs_x264"
    assert basic.get("Video", "BaseCX") == "1920"
    saves = json.loads(basic.get("Hotkeys", "ReplayBuffer"))["ReplayBuffer.Save"]
    assert saves == [{"key": "OBS_KEY_F8", "shift": True}, {"key": "OBS_KEY_F8"}]  # theirs kept
    encoder = json.loads((profile / "recordEncoder.json").read_text())
    assert encoder == {"rate_control": "CRF", "keyint_sec": 2}  # only the keyframes
    data = json.loads((scenes / "FinalsClipper.json").read_text(encoding="utf-8"))
    assert data["sources"][0]["settings"] == {
        "capture_mode": "window",
        "window": "THE FINALS::Discovery-d.exe",
        "priority": 2,
    }
    assert setup["saved"] == {"OBS_WS_PASSWORD": "users-own"}  # OBS's password is kept
    assert inspect(setup["config"], root).ready  # type: ignore[arg-type]


def test_a_capture_is_added_to_the_current_scene(setup: dict[str, object]) -> None:
    root: Path = setup["root"]  # type: ignore[assignment]
    scenes = root / "basic" / "scenes"
    scenes.mkdir(parents=True)
    a = {"id": "scene", "name": "A", "settings": {"id_counter": 3, "items": [{"id": 3}]}}
    b = {"id": "scene", "name": "B", "settings": {"items": []}}
    collection = {"current_scene": "B", "sources": [a, b]}
    (scenes / "FinalsClipper.json").write_text(json.dumps(collection))
    run(setup)
    data = json.loads((scenes / "FinalsClipper.json").read_text(encoding="utf-8"))
    by_name = {s["name"]: s for s in data["sources"]}
    assert len(by_name["A"]["settings"]["items"]) == 1
    [item] = by_name["B"]["settings"]["items"]
    assert item["source_uuid"] == by_name["Захват игры"]["uuid"] and item["id"] == 1


def test_it_refuses_while_obs_runs_or_without_obs(setup: dict[str, object]) -> None:
    with pytest.raises(SetupError, match="запущен"):
        run(setup, running=lambda: [123])
    with pytest.raises(SetupError, match="не установлен"):
        run(setup, find_exe=lambda exe: None)
    assert not (setup["root"]).exists()  # type: ignore[attr-defined]


def test_a_password_the_clipper_does_not_know(setup: dict[str, object]) -> None:
    root: Path = setup["root"]  # type: ignore[assignment]
    run(setup)
    os.environ["OBS_WS_PASSWORD"] = "something else"
    assert inspect(setup["config"], root).problems == ["клиппер не знает пароль WebSocket"]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("gpu", "version", "encoder"),
    [
        ("NVIDIA GeForce RTX 3060", (33,), "obs_nvenc_h264_tex"),
        ("NVIDIA GeForce GTX 1060", (29, 1), "jim_nvenc"),
        ("AMD Radeon RX 7800 XT", (33,), "h264_texture_amf"),
        ("Intel(R) Arc(TM) A770", (33,), "obs_qsv11_v2"),
        ("Microsoft Basic Display Adapter", (33,), "obs_x264"),
    ],
)
def test_the_encoder_follows_the_gpu(gpu: str, version: tuple[int, ...], encoder: str) -> None:
    name, settings = record_encoder(Machine(1920, 1080, gpu, version))
    assert name == encoder and settings["keyint_sec"] == 2


def test_the_status_page_points_to_the_set_up(tmp_path: Path) -> None:
    from test_ui import no_game

    from finals_clipper.ui.server import StatusApp
    from finals_clipper.ui.status import Check, Level

    path = write_config(tmp_path)
    (tmp_path / "obs64.exe").write_bytes(b"")
    off = Check("obs", "OBS", Level.OFF, "не запущен")
    app = StatusApp(path, None, locate=no_game, obs_probe=lambda *a, **k: off)
    [obs] = [c for c in app.status_payload()["checks"] if c["key"] == "obs"]
    assert obs["level"] == "warn" and "Настройка OBS" in obs["summary"]
    assert app.obs_setup_state()["problems"]


def test_a_websocket_without_a_password_is_left_so(setup: dict[str, object]) -> None:
    root: Path = setup["root"]  # type: ignore[assignment]
    ws_file = root / "plugin_config" / "obs-websocket" / "config.json"
    ws_file.parent.mkdir(parents=True)
    ws_file.write_text('{"server_enabled": true, "auth_required": false, "server_port": 4455}')
    result = run(setup)
    ws = json.loads(ws_file.read_text())
    assert ws["auth_required"] is False and "server_password" not in ws and ws["server_port"] == 1
    assert setup["saved"] == {}  # no password to keep
    assert any("без пароля" in line for line in result.done)
    assert inspect(setup["config"], root).ready  # type: ignore[arg-type]
