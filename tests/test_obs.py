from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from test_ui import write_config

from finals_clipper.config import load_config
from finals_clipper.obs import (
    ObsAuthError,
    ObsClient,
    ObsError,
    ObsMonitor,
    ObsState,
    auth_string,
    has_picture,
    read_state,
)
from finals_clipper.ui.status import Level, check_obs

PASSWORD = "Zq7-secret"


def png_url(image: np.ndarray) -> str:
    return "data:image/png;base64," + base64.b64encode(cv2.imencode(".png", image)[1]).decode()


def game_picture() -> np.ndarray:
    img = np.zeros((90, 160, 4), np.uint8)
    img[..., :3] = (40, 120, 200)
    img[..., 3] = 255
    return img


class FakeObs:
    """obs-websocket v5 as far as the client uses it."""

    def __init__(self, *, password: str | None = PASSWORD, hooked: bool = True) -> None:
        self.password = password
        self.hooked = hooked
        self.capture: dict[str, Any] | None = {
            "sourceName": "Игра",
            "inputKind": "game_capture",
            "sceneItemEnabled": True,
        }
        self.recording = False
        self.settings: dict[str, Any] | None = None
        self.connections = 0
        self.requests: list[str] = []

    def connect(self, url: str, timeout: float) -> FakeSocket:
        assert url == "ws://localhost:1"
        self.connections += 1
        return FakeSocket(self)

    def answer(self, kind: str, data: dict[str, Any]) -> dict[str, Any] | None:
        self.requests.append(kind)
        if kind == "GetVersion":
            return {"obsVersion": "32.0.4"}
        if kind == "GetRecordStatus":
            return {"outputActive": self.recording, "outputDuration": 754_000}
        if kind == "GetRecordDirectory":
            return {"recordDirectory": "D:/video"}
        if kind == "GetCurrentProgramScene":
            return {"sceneName": "Игра", "currentProgramSceneName": "Игра"}
        if kind == "GetSceneItemList":
            assert data == {"sceneName": "Игра"}
            webcam = {"sourceName": "Камера", "inputKind": "dshow_input", "sceneItemEnabled": True}
            if self.capture:
                size = 1920 if self.hooked else 0
                self.capture["sceneItemTransform"] = {"sourceWidth": size, "sourceHeight": size}
            return {"sceneItems": [webcam] + ([self.capture] if self.capture else [])}
        if kind == "GetInputSettings":
            assert data == {"inputName": "Игра"}
            window = "\u200bTHE FINALS:MotivatedYak&1f9f7884:Discovery-d.exe"
            return {
                "inputKind": "game_capture",
                "inputSettings": self.settings
                or {"capture_mode": "window", "window": window, "priority": 2},
            }
        if kind == "GetSourceScreenshot":
            assert data["sourceName"] == "Игра" and data["imageFormat"] == "png"
            return {"imageData": png_url(game_picture())} if self.hooked else None
        raise AssertionError(kind)


class FakeSocket:
    SALT, CHALLENGE = "c2FsdA==", "Y2hhbGxlbmdl"

    def __init__(self, obs: FakeObs) -> None:
        self.obs = obs
        auth = {"salt": self.SALT, "challenge": self.CHALLENGE} if obs.password else None
        hello = {"obsWebSocketVersion": "5.6.3", "rpcVersion": 1}
        if auth:
            hello["authentication"] = auth
        self.outbox = [json.dumps({"op": 0, "d": hello})]
        self.closed = False

    def send(self, payload: str) -> None:
        message = json.loads(payload)
        op, d = message["op"], message["d"]
        if op == 1:
            expected = (
                auth_string(self.obs.password, self.SALT, self.CHALLENGE)
                if self.obs.password
                else None
            )
            if d.get("authentication") != expected:
                self.outbox.append("")  # OBS closes the socket (code 4009)
                return
            self.outbox.append(json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}))
        elif op == 6:
            data = self.obs.answer(d["requestType"], d.get("requestData", {}))
            status = (
                {"result": True, "code": 100}
                if data is not None
                else {"result": False, "code": 702, "comment": "Failed to render"}
            )
            reply = {"requestType": d["requestType"], "requestId": d["requestId"]}
            reply["requestStatus"] = status
            if data is not None:
                reply["responseData"] = data
            self.outbox.append(json.dumps({"op": 5, "d": {"eventType": "x"}}))  # noise
            self.outbox.append(json.dumps({"op": 7, "d": reply}))

    def recv(self) -> str:
        return self.outbox.pop(0) if self.outbox else ""

    def close(self) -> None:
        self.closed = True


def test_auth_string_follows_the_protocol() -> None:
    # Worked by hand from the obs-websocket v5 description.
    import hashlib

    secret = base64.b64encode(hashlib.sha256(b"pw" + b"salt").digest())
    expected = base64.b64encode(hashlib.sha256(secret + b"ch").digest()).decode()
    assert auth_string("pw", "salt", "ch") == expected


def test_client_authenticates_and_reads_the_capture() -> None:
    obs = FakeObs()
    client = ObsClient("localhost", 1, PASSWORD, connect=obs.connect)
    state = read_state(client)
    assert state.version == "32.0.4" and state.scene == "Игра"
    assert state.capture_source == "Игра" and state.capture_visible and state.capturing
    assert state.frame is not None and state.frame.startswith(b"\xff\xd8")
    assert state.record_dir == "D:/video" and not state.recording
    assert state.capture_target == "окно Discovery-d.exe" and state.capture_problem == ""

    obs.recording, obs.hooked = True, False
    state = read_state(client)  # same connection
    assert obs.connections == 1
    assert state.recording and state.record_s == 754.0
    assert not state.capturing and state.frame is None  # OBS cannot render an unhooked capture
    assert "не подцепился" in state.capture_problem
    assert obs.requests.count("GetSourceScreenshot") == 1  # never asked of a 0x0 source

    obs.settings = {"capture_mode": "any_fullscreen"}
    assert read_state(client).capture_target == "любое полноэкранное приложение"

    obs.capture = None
    assert read_state(client).capture_source is None


def test_wrong_or_missing_password() -> None:
    obs = FakeObs()
    with pytest.raises(ObsAuthError, match="не принял пароль"):
        ObsClient("localhost", 1, "wrong", connect=obs.connect).request("GetVersion")
    with pytest.raises(ObsAuthError, match="переменная окружения"):
        ObsClient("localhost", 1, None, connect=obs.connect).request("GetVersion")
    no_auth = FakeObs(password=None)
    assert ObsClient("localhost", 1, None, connect=no_auth.connect).request("GetVersion")


def test_monitor_backs_off_after_a_refused_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(write_config(tmp_path)).obs
    obs, now = FakeObs(), [0.0]
    monitor = ObsMonitor(connect=obs.connect, clock=lambda: now[0], auth_retry_s=30)
    monkeypatch.setenv("OBS_WS_PASSWORD", "wrong")
    with pytest.raises(ObsAuthError):
        monitor.read(config)
    now[0] = 10
    with pytest.raises(ObsAuthError):
        monitor.read(config)
    assert obs.connections == 1  # no new attempt within 30 s
    monkeypatch.setenv("OBS_WS_PASSWORD", PASSWORD)  # a new password is tried at once
    assert monitor.read(config).capturing and monitor.last is not None
    assert obs.connections == 2


def test_monitor_reconnects_after_a_drop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_config(write_config(tmp_path)).obs
    monkeypatch.setenv("OBS_WS_PASSWORD", PASSWORD)
    obs = FakeObs()
    monitor = ObsMonitor(connect=obs.connect)
    monitor.read(config)

    def gone(url: str, timeout: float) -> FakeSocket:
        raise ConnectionRefusedError("refused")

    assert monitor._client is not None
    monitor._client._ws.outbox.append("")  # type: ignore[union-attr]
    monitor._client._ws.send = lambda payload: None  # type: ignore[union-attr,method-assign]
    with pytest.raises(ObsError):
        monitor.read(config)
    assert monitor.last is None
    monitor._client._connect = gone
    with pytest.raises(ObsError, match="не удалось подключиться"):
        monitor.read(config)
    monitor._client._connect = obs.connect
    assert monitor.read(config).capturing


def test_has_picture() -> None:
    assert has_picture(game_picture())
    assert not has_picture(np.zeros((90, 160, 4), np.uint8))  # transparent
    black = np.zeros((90, 160, 3), np.uint8)
    assert not has_picture(black)
    black[:20] = 200
    assert has_picture(black)


def state(**changes: Any) -> ObsState:
    base = {
        "version": "32.0.4",
        "recording": False,
        "record_s": 0.0,
        "record_dir": "D:/video",
        "scene": "Игра",
        "capture_source": "Игра",
        "capture_visible": True,
        "capturing": True,
    }
    return ObsState(**{**base, **changes})


def test_check_obs_reports_the_game_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(write_config(tmp_path)).obs
    (tmp_path / "obs64.exe").write_bytes(b"")
    monkeypatch.setenv("OBS_WS_PASSWORD", PASSWORD)

    def check(s: ObsState | Exception, game: bool = True) -> tuple[Level, str]:
        def query() -> ObsState:
            if isinstance(s, Exception):
                raise s
            return s

        c = check_obs(
            config,
            probe_port=lambda h, p: True,
            is_running=lambda n: True,
            query=query,
            game_running=game,
        )
        assert PASSWORD not in json.dumps(c.payload())
        return c.level, c.summary

    assert check(state()) == (Level.OK, "захватывает игру")
    assert check(state(recording=True, record_s=754)) == (
        Level.OK,
        "захватывает игру, идёт запись 12:34",
    )
    level, summary = check(state(capturing=False))
    assert level is Level.WARN and "не захватывает" in summary
    windowed = state(capturing=False, capture_target="любое полноэкранное приложение")
    assert "игра в окне" in check(windowed)[1]
    assert check(state(capturing=False), game=False) == (Level.OK, "подключён, ждёт игру")
    level, summary = check(state(capture_source=None))
    assert level is Level.WARN and "нет источника" in summary
    assert check(state(capture_visible=False))[0] is Level.WARN
    assert check(ObsAuthError("OBS не принял пароль из переменной окружения")) == (
        Level.ERROR,
        "OBS не принял пароль из переменной окружения",
    )
