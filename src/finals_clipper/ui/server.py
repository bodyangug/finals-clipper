"""HTTP server for the status page, on 127.0.0.1 only.

Read-only: it reports checks, serves previews and plays existing clips. Nothing on the page
starts, stops or deletes anything.
"""

from __future__ import annotations

import json
import threading
import time
import webbrowser
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from finals_clipper.events import EventType
from finals_clipper.game import GameState, find_game
from finals_clipper.process import ClipSidecar
from finals_clipper.review.server import CHUNK, parse_range
from finals_clipper.ui.status import (
    Check,
    Level,
    check_clips,
    check_config,
    check_game,
    check_obs,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from finals_clipper.config import AppConfig
    from finals_clipper.ui.live import LiveDetector

CLIP_TYPES = {".mp4": "video/mp4", ".mkv": "video/x-matroska"}


class NotFoundError(Exception):
    pass


class _Cached:
    """Re-run a check at most every `ttl_s` seconds; the page polls every second."""

    def __init__(self, ttl_s: float, fn: Callable[[], Any]) -> None:
        self._ttl, self._fn = ttl_s, fn
        self._at = -1e9
        self._value: Any = None
        self._lock = threading.Lock()

    def get(self) -> Any:
        with self._lock:
            now = time.monotonic()
            if now - self._at >= self._ttl:
                self._value, self._at = self._fn(), now
            return self._value


class StatusApp:
    def __init__(
        self,
        config_path: Path,
        live: LiveDetector | None = None,
        *,
        output_dir: Path | None = None,
        locate: Callable[[str], GameState] = find_game,
    ) -> None:
        self.config_path = config_path
        self.live = live
        self._output_override = output_dir
        self._locate = locate
        self._config = _Cached(3.0, lambda: check_config(config_path))
        self._obs = _Cached(3.0, self._check_obs)
        self._clips = _Cached(5.0, self._check_clips)
        self._game = _Cached(2.0, self._check_game)

    @property
    def config(self) -> AppConfig | None:
        config, _ = self._config.get()
        return config  # type: ignore[no-any-return]

    def output_dir(self) -> Path | None:
        if self._output_override is not None:
            return self._output_override
        config = self.config
        return config.clip.output_dir if config else None

    def _check_obs(self) -> Check:
        config = self.config
        if config is None:
            return Check("obs", "OBS", Level.OFF, "нет конфига")
        return check_obs(config.obs)

    def _check_clips(self) -> tuple[Check, list[Any]]:
        out = self.output_dir()
        if out is None:
            return Check("clips", "Клипы", Level.OFF, "нет конфига"), []
        return check_clips(out)

    def status_payload(self) -> dict[str, Any]:
        config, config_check = self._config.get()
        clips_check, clips = self._clips.get()
        live = self.live.snapshot() if self.live else None
        checks = [
            self._game.get(),
            self._source_check(live),
            self._detector_check(config, live),
            self._obs.get(),
            clips_check,
            config_check,
        ]
        return {
            "checks": [c.payload() for c in checks],
            "live": live,
            "clips": [asdict(c) for c in clips],
        }

    def _check_game(self) -> Check:
        config = self.config
        name = config.game.process_name if config else "Discovery.exe"
        try:
            state = self._locate(name)
        except OSError as exc:
            return Check("game", "Игра", Level.ERROR, f"не удалось проверить: {exc}")
        return check_game(state, config.capture.template_resolution if config else None)

    def _source_check(self, live: dict[str, Any] | None) -> Check:
        if live is None:
            return Check("source", "Захват", Level.OFF, "источник кадров не запущен")
        size = live["frame_size"]
        details = [
            ("источник", live["source"]),
            ("кадр", f"{size[0]}×{size[1]}" if size else "—"),
            ("кадров/с", f"{live['fps']:g}"),
            ("кадров всего", str(live["frames"])),
        ]
        if live["error"]:
            return Check("source", "Захват", Level.ERROR, live["error"], details)
        if live["finished"]:
            return Check("source", "Захват", Level.OFF, "запись закончилась", details)
        if not live["frames"]:
            return Check("source", "Захват", Level.WARN, "ждём первый кадр…", details)
        if live["fps"] == 0:
            return Check("source", "Захват", Level.WARN, "кадры не приходят", details)
        return Check(
            "source", "Захват", Level.OK, f"{live['source']}, {live['fps']:g} кадр/с", details
        )

    def _detector_check(self, config: AppConfig | None, live: dict[str, Any] | None) -> Check:
        if config is None:
            return Check("detector", "Детектор", Level.OFF, "нет конфига")
        if live is None:
            return Check("detector", "Детектор", Level.OFF, "нет источника кадров")
        details: list[tuple[str, str]] = []
        level = Level.OK
        for track in live["tracks"]:
            if track["error"]:
                level = Level.ERROR
                details.append((track["kind"], track["error"]))
            else:
                details.append(
                    (track["kind"], f"score {track['score']:.2f} / порог {track['threshold']}")
                )
        size, res = live["frame_size"], config.capture.template_resolution
        if size and res and tuple(size) != tuple(res):
            if level is Level.OK:
                level = Level.WARN
            details.append(
                ("разрешение", f"кадр {size[0]}×{size[1]}, а шаблоны сняты под {res[0]}×{res[1]}")
            )
        events = live["events"]
        details.append(("событий", str(len(events))))
        if level is Level.ERROR:
            summary = "шаблоны не подходят к кадру"
        elif level is Level.WARN:
            summary = "разрешение не совпадает с шаблонами: нужна перекалибровка"
        elif events:
            summary = f"работает, последнее: {events[0]['kind']} {events[0]['confidence']:.2f}"
        else:
            summary = "работает, событий пока нет"
        return Check("detector", "Детектор", level, summary, details)

    def clip_file(self, relative: str) -> Path:
        """A clip in the clip folder that has a sidecar naming it; nothing else is served."""
        out = self.output_dir()
        if out is None:
            raise NotFoundError(relative)
        base = out.resolve()
        path = (base / relative).resolve()
        if base not in path.parents or path.suffix not in CLIP_TYPES or not path.is_file():
            raise NotFoundError(relative)
        try:
            sidecar = ClipSidecar.model_validate_json(path.with_suffix(".json").read_bytes())
        except (OSError, ValueError):
            raise NotFoundError(relative) from None
        if sidecar.clip != path.name:
            raise NotFoundError(relative)
        return path


def make_handler(app: StatusApp, allowed_hosts: set[str]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FinalsClipperStatus"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.headers.get("Host", "") not in allowed_hosts:
                self._send(b'{"error":"forbidden host"}', "application/json", HTTPStatus.FORBIDDEN)
                return
            path = urlsplit(self.path).path
            try:
                self._get(path)
            except NotFoundError:
                self._send(b'{"error":"not found"}', "application/json", HTTPStatus.NOT_FOUND)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass

        def _get(self, path: str) -> None:
            if path == "/":
                page = resources.files("finals_clipper.ui").joinpath("page.html")
                self._send(page.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/status":
                self._send(json.dumps(app.status_payload()).encode(), "application/json")
            elif path == "/api/preview.jpg":
                self._image(app.live.preview_jpeg() if app.live else None)
            elif path.startswith("/api/roi/") and path.endswith(".jpg"):
                try:
                    kind = EventType(path.removeprefix("/api/roi/").removesuffix(".jpg"))
                except ValueError:
                    raise NotFoundError(path) from None
                self._image(app.live.crop_jpeg(kind) if app.live else None)
            elif path.startswith("/clips/"):
                self._file(app.clip_file(unquote(path.removeprefix("/clips/"))))
            else:
                raise NotFoundError(path)

        def _image(self, data: bytes | None) -> None:
            if data is None:
                raise NotFoundError("image")
            self._send(data, "image/jpeg")

        def _send(
            self, payload: bytes, content_type: str, status: HTTPStatus = HTTPStatus.OK
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _file(self, path: Path) -> None:
            size = path.stat().st_size
            try:
                span = parse_range(self.headers.get("Range"), size)
            except ValueError:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = span if span else (0, size - 1)
            self.send_response(HTTPStatus.PARTIAL_CONTENT if span else HTTPStatus.OK)
            self.send_header("Content-Type", CLIP_TYPES[path.suffix])
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if span:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = end - start + 1
                while remaining > 0 and (chunk := fh.read(min(CHUNK, remaining))):
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    return Handler


def start_server(app: StatusApp, port: int = 0) -> ThreadingHTTPServer:
    hosts: set[str] = set()

    class _Server(ThreadingHTTPServer):
        daemon_threads = True

    server = _Server(("127.0.0.1", port), make_handler(app, hosts))
    real_port = server.server_address[1]
    hosts.update({f"127.0.0.1:{real_port}", f"localhost:{real_port}"})
    return server


def serve(app: StatusApp, port: int = 0, open_browser: bool = True) -> None:
    server = start_server(app, port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"status page: {url}  (Ctrl+C to stop)", flush=True)
    if app.live is not None:
        app.live.start()
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app.live is not None:
            app.live.stop()
        server.server_close()
