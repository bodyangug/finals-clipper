"""A small obs-websocket (protocol v5) client and a reader of what OBS is doing.

Requests only: no event subscriptions. The password comes from the environment variable named
in the config and is used only to answer OBS's challenge; it is never logged, stored or shown.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import itertools
import json
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import cv2
import numpy as np
import websocket

if TYPE_CHECKING:
    from collections.abc import Callable

    from finals_clipper.config import ObsConfig

RPC_VERSION = 1
GAME_CAPTURE = "game_capture"


class ObsError(Exception):
    """OBS could not be reached or refused a request; the message is safe to show."""


class ObsAuthError(ObsError):
    pass


class ObsRequestError(ObsError):
    def __init__(self, request: str, code: int, comment: str) -> None:
        super().__init__(f"{request}: {comment or 'error'} (code {code})")
        self.code = code


class Socket(Protocol):
    def send(self, payload: str) -> Any: ...
    def recv(self) -> Any: ...
    def close(self) -> Any: ...


def _connect(url: str, timeout: float) -> Socket:
    return websocket.create_connection(url, timeout=timeout)


def auth_string(password: str, salt: str, challenge: str) -> str:
    """The answer to OBS's challenge, as the obs-websocket v5 protocol defines it."""
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest())
    return base64.b64encode(hashlib.sha256(secret + challenge.encode()).digest()).decode()


class ObsClient:
    """One connection to obs-websocket. Thread-safe: requests are sent one at a time."""

    def __init__(
        self,
        host: str,
        port: int,
        password: str | None,
        *,
        timeout_s: float = 2.0,
        connect: Callable[[str, float], Socket] = _connect,
    ) -> None:
        self.url = f"ws://{host}:{port}"
        self._password = password
        self._timeout = timeout_s
        self._connect = connect
        self._ws: Socket | None = None
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def close(self) -> None:
        with self._lock:
            self._drop()

    def request(self, kind: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one request and return its `responseData`; ObsError if it fails."""
        with self._lock:
            ws = self._ws or self._open()
            rid = str(next(self._ids))
            message: dict[str, Any] = {"requestType": kind, "requestId": rid}
            if data:
                message["requestData"] = data
            try:
                ws.send(json.dumps({"op": 6, "d": message}))
                while True:
                    reply = self._recv(ws)
                    if reply.get("op") == 7 and reply["d"].get("requestId") == rid:
                        break
            except ObsError:
                self._drop()
                raise
            except (OSError, websocket.WebSocketException) as exc:
                self._drop()
                raise ObsError(f"соединение с OBS прервалось: {exc}") from None
            status = reply["d"].get("requestStatus", {})
            if not status.get("result"):
                raise ObsRequestError(kind, int(status.get("code", 0)), status.get("comment", ""))
            return reply["d"].get("responseData") or {}

    def _open(self) -> Socket:
        try:
            ws = self._connect(self.url, self._timeout)
        except (OSError, websocket.WebSocketException) as exc:
            raise ObsError(f"не удалось подключиться к {self.url}: {exc}") from None
        try:
            hello = self._recv(ws)
            if hello.get("op") != 0:
                raise ObsError("OBS ответил не по протоколу obs-websocket v5")
            identify: dict[str, Any] = {"rpcVersion": RPC_VERSION, "eventSubscriptions": 0}
            challenge = hello["d"].get("authentication")
            if challenge:
                if not self._password:
                    raise ObsAuthError("OBS просит пароль, а переменная окружения с ним пуста")
                identify["authentication"] = auth_string(
                    self._password, challenge["salt"], challenge["challenge"]
                )
            ws.send(json.dumps({"op": 1, "d": identify}))
            try:
                identified = self._recv(ws)
            except ObsError:
                if challenge:
                    raise ObsAuthError("OBS не принял пароль из переменной окружения") from None
                raise
            if identified.get("op") != 2:
                raise ObsError("OBS не подтвердил подключение")
        except (OSError, websocket.WebSocketException) as exc:
            ws.close()
            if challenge_was_sent(exc):
                raise ObsAuthError("OBS не принял пароль из переменной окружения") from None
            raise ObsError(f"OBS оборвал подключение: {exc}") from None
        except ObsError:
            ws.close()
            raise
        self._ws = ws
        return ws

    @staticmethod
    def _recv(ws: Socket) -> dict[str, Any]:
        raw = ws.recv()
        if not raw:
            raise ObsError("OBS закрыл соединение")
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            raise ObsError("OBS прислал не JSON") from None
        if not isinstance(message, dict) or not isinstance(message.get("d"), dict):
            raise ObsError("OBS прислал сообщение не по протоколу")
        return message

    def _drop(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(OSError, websocket.WebSocketException):
                self._ws.close()
            self._ws = None


def challenge_was_sent(exc: BaseException) -> bool:
    """OBS closes with code 4009 when the password is wrong."""
    return "4009" in str(exc)


@dataclass(frozen=True, slots=True)
class ObsState:
    """What OBS reports: its version, the recording and whether its game capture has a picture."""

    version: str
    recording: bool
    record_s: float
    record_dir: str
    scene: str
    capture_source: str | None  # a game capture in the current scene, if any
    capture_visible: bool  # shown in the scene that is being recorded
    capturing: bool  # the game capture has a picture (it is hooked into the game)
    frame: bytes | None = field(default=None, repr=False)  # JPEG of that picture
    capture_target: str = ""  # what the capture looks for, e.g. "окно Discovery-d.exe"
    capture_problem: str = ""  # why it has no picture, when it has none


def has_picture(image: np.ndarray, *, min_share: float = 0.05) -> bool:
    """True if enough of the image is neither transparent nor black.

    An unhooked game capture renders as an empty (transparent) image.
    """
    if image.ndim == 2:
        lit = image > 16
    else:
        lit = image[..., :3].max(axis=2) > 16
        if image.shape[2] == 4:
            lit &= image[..., 3] > 0
    return bool(lit.mean() >= min_share)


def decode_image(data_url: str) -> np.ndarray | None:
    _, _, encoded = data_url.partition("base64,")
    try:
        raw = base64.b64decode(encoded or data_url, validate=False)
    except ValueError:
        return None
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
    return image if image is not None and image.size else None


def _jpeg(image: np.ndarray) -> bytes | None:
    if image.ndim == 3 and image.shape[2] == 4:
        alpha = image[..., 3:4].astype(np.float32) / 255
        image = (image[..., :3].astype(np.float32) * alpha).astype(np.uint8)
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return buf.tobytes() if ok else None


CAPTURE_MODES = {
    "any_fullscreen": "любое полноэкранное приложение",
    "hotkey": "окно по горячей клавише",
}


def capture_target(settings: dict[str, Any]) -> str:
    """Describe a game capture's target; OBS stores a window as "title:class:exe"."""
    mode = settings.get("capture_mode", "any_fullscreen")
    if mode == "window":
        exe = str(settings.get("window", "")).rsplit(":", 1)[-1]
        return f"окно {exe}" if exe else "окно (не выбрано)"
    return CAPTURE_MODES.get(mode, str(mode))


def _blank_reason(image: np.ndarray | None) -> str:
    if image is None:
        return "OBS не может отрисовать источник: он не подцепился к игре"
    if image.ndim == 3 and image.shape[2] == 4 and not (image[..., 3] > 0).any():
        return "кадр источника прозрачный: он не подцепился к игре"
    return "кадр источника чёрный"


def find_game_capture(client: ObsClient) -> tuple[str, dict[str, Any] | None]:
    """`(program scene, its game capture item)`: the shown one first; None if it has none."""
    scene_data = client.request("GetCurrentProgramScene")
    scene = scene_data.get("sceneName") or scene_data.get("currentProgramSceneName") or ""
    items = client.request("GetSceneItemList", {"sceneName": scene}).get("sceneItems", [])
    captures = [i for i in items if i.get("inputKind") == GAME_CAPTURE]
    shown = [i for i in captures if i.get("sceneItemEnabled")]
    return scene, (shown or captures or [None])[0]


def hooked(item: dict[str, Any]) -> bool:
    """An unhooked game capture is 0x0; asking for its screenshot only makes OBS log errors."""
    transform = item.get("sceneItemTransform") or {}
    return bool(transform.get("sourceWidth", 1) > 0 and transform.get("sourceHeight", 1) > 0)


def game_frame(client: ObsClient, width: int) -> np.ndarray | None:
    """The game as OBS captures it, BGR(A), `width` px wide; None while OBS has no picture."""
    _, item = find_game_capture(client)
    if item is None or not hooked(item):
        return None
    try:
        shot = client.request(
            "GetSourceScreenshot",
            {"sourceName": item.get("sourceName"), "imageFormat": "png", "imageWidth": width},
        )
    except ObsRequestError:
        return None
    image = decode_image(shot.get("imageData", ""))
    return image if image is not None and has_picture(image) else None


def read_state(client: ObsClient, *, preview_width: int = 320) -> ObsState:
    version = client.request("GetVersion").get("obsVersion", "?")
    record = client.request("GetRecordStatus")
    record_dir = client.request("GetRecordDirectory").get("recordDirectory", "")
    scene, item = find_game_capture(client)
    source = item.get("sourceName") if item else None
    capturing, frame, target, problem = False, None, "", ""
    if source:
        try:
            settings = client.request("GetInputSettings", {"inputName": source})
            target = capture_target(settings.get("inputSettings", {}))
        except ObsRequestError:
            target = ""
        if item is not None and not hooked(item):
            # Unhooked: the source is 0x0. Asking for its screenshot only makes OBS log an
            # error ("Failed to create staging surface") on every poll.
            problem = "источник 0×0: OBS не подцепился к игре"
        else:
            try:
                shot = client.request(
                    "GetSourceScreenshot",
                    {"sourceName": source, "imageFormat": "png", "imageWidth": preview_width},
                )
            except ObsRequestError:
                shot = {}
            image = decode_image(shot.get("imageData", "")) if shot else None
            if image is not None:
                capturing = has_picture(image)
                frame = _jpeg(image) if capturing else None
            if not capturing:
                problem = _blank_reason(image)
    return ObsState(
        version=version,
        recording=bool(record.get("outputActive")),
        record_s=float(record.get("outputDuration") or 0) / 1000,
        record_dir=record_dir,
        scene=scene,
        capture_source=source,
        capture_visible=bool(item and item.get("sceneItemEnabled")),
        capturing=capturing,
        frame=frame,
        capture_target=target,
        capture_problem=problem,
    )


class ObsMonitor:
    """Keeps one connection for the status page and reconnects when the config changes.

    After a refused password it waits `auth_retry_s` before trying again, so a wrong password
    does not fill OBS's log.
    """

    def __init__(
        self,
        *,
        connect: Callable[[str, float], Socket] = _connect,
        clock: Callable[[], float] = time.monotonic,
        auth_retry_s: float = 30.0,
    ) -> None:
        self._connect = connect
        self._clock = clock
        self._auth_retry_s = auth_retry_s
        self._client: ObsClient | None = None
        self._key: tuple[str, int, str | None] | None = None
        self._auth_failed: tuple[float, ObsAuthError] | None = None
        self._lock = threading.Lock()
        self._held_until = -1e9
        self.last: ObsState | None = None

    def hold(self, seconds: float) -> None:
        """Close the connection and stay away for a while: OBS is being closed.

        An idle connection left open keeps OBS from finishing its shutdown: it waits for the
        client to answer the close handshake, which an idle client never reads.
        """
        with self._lock:
            self._held_until = self._clock() + seconds
            if self._client is not None:
                self._client.close()
            self.last = None

    def read(self, config: ObsConfig) -> ObsState:
        with self._lock:
            if self._clock() < self._held_until:
                raise ObsError("OBS закрывается")
            key = (config.host, config.port, config.password())
            if key != self._key:
                if self._client is not None:
                    self._client.close()
                self._client = ObsClient(key[0], key[1], key[2], connect=self._connect)
                self._key, self._auth_failed = key, None
            assert self._client is not None
            if self._auth_failed and self._clock() - self._auth_failed[0] < self._auth_retry_s:
                raise self._auth_failed[1]
            try:
                state = read_state(self._client)
            except ObsAuthError as exc:
                self._auth_failed = (self._clock(), exc)
                self.last = None
                raise
            except ObsError:
                self._client.close()
                self.last = None
                raise
            self._auth_failed = None
            self.last = state
            return state

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
