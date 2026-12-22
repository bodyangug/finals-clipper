"""The app's local web server: the overview, the clips and the settings pages.

Binds to 127.0.0.1 only and checks the Host header, so other machines and web pages
(DNS rebinding) cannot reach it. Requests that change anything must be JSON from the page's
own origin, which a form on another site cannot send.

The pages are files in `ui/`; what they show and do is under `/api/`: `StatusApp` answers
for the state and the settings, `ClipLibrary` for the clips.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from finals_clipper.events import EventType
from finals_clipper.ui.clips import ApiError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from finals_clipper.ui.clips import ClipLibrary
    from finals_clipper.ui.server import StatusApp

PAGES = {
    "/": "page.html",
    "/clips": "clips.html",
    "/settings": "settings.html",
    "/about": "about.html",
    "/welcome": "welcome.html",
}
ASSETS = {
    "/theme.css": ("theme.css", "text/css; charset=utf-8"),
    "/logo.svg": ("logo.svg", "image/svg+xml"),
}
VIDEO_TYPES = {".mp4": "video/mp4", ".mkv": "video/x-matroska"}
MAX_BODY = 64 * 1024
CHUNK = 256 * 1024
_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")

log = logging.getLogger(__name__)


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Return the inclusive byte range to send, or None for the whole file.

    Raises ValueError for a range that cannot be satisfied (HTTP 416).
    """
    if not header:
        return None
    match = _RANGE.match(header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        raise ValueError(header)
    first, last = match.group(1), match.group(2)
    if not first:  # suffix range: the last N bytes
        length = int(last)
        if length == 0:
            raise ValueError(header)
        return max(0, size - length), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or end < start:
        raise ValueError(header)
    return start, end


def _ui_file(name: str) -> bytes:
    return resources.files("finals_clipper.ui").joinpath(name).read_bytes()


def make_handler(
    clips: ClipLibrary, status: StatusApp, allowed_hosts: set[str]
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FinalsClipper"

        def log_message(self, format: str, *args: Any) -> None:
            pass  # keep the console clean; errors are reported in responses

        # --- routing ------------------------------------------------------------------

        def do_GET(self) -> None:
            self._dispatch(self._get)

        def do_POST(self) -> None:
            self._dispatch(self._post, changes=True)

        def do_DELETE(self) -> None:
            self._dispatch(self._delete, changes=True)

        def _dispatch(self, route: Any, *, changes: bool = False) -> None:
            if self.headers.get("Host", "") not in allowed_hosts:
                self._refuse("forbidden host")
                return
            if changes and not self._same_origin():
                self._refuse("forbidden origin")
                return
            if not self._own_page():
                self._refuse("forbidden site")
                return
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                route(url.path, query)
            except ApiError as exc:
                self._json({"error": str(exc)}, exc.status)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass  # the browser cancelled a video request; normal while seeking
            except Exception as exc:  # a bug or a broken file: answer, do not drop the line
                log.exception("%s %s failed", self.command, url.path)
                with contextlib.suppress(OSError):
                    self._json(
                        {"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR
                    )

        def _own_page(self) -> bool:
            """Not a request another site's page makes (a picture, a frame, a fetch): browsers
            say so in Sec-Fetch-Site. Following a link to the app is fine."""
            site = self.headers.get("Sec-Fetch-Site")
            if site is None or site in ("same-origin", "none"):
                return True
            navigates = self.headers.get("Sec-Fetch-Mode") == "navigate"
            return navigates and self.headers.get("Sec-Fetch-Dest") == "document"

        def end_headers(self) -> None:
            # Never inside another site's frame; content types as sent.
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            super().end_headers()

        def _refuse(self, reason: str) -> None:
            """403, after reading the body: a socket closed with unread data is reset on
            Windows, and the client would see a broken connection instead of the answer."""
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= MAX_BODY:
                self.rfile.read(length)
            else:
                self.close_connection = True
            self._json({"error": reason}, HTTPStatus.FORBIDDEN)

        def _same_origin(self) -> bool:
            """JSON only (a cross-site form cannot send it) and, if sent, our own Origin."""
            kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            origin = self.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc not in allowed_hosts:
                return False
            return kind == "application/json"

        def _get(self, path: str, q: dict[str, str]) -> None:
            live = status.live
            if path in PAGES:
                self._send(_ui_file(PAGES[path]), "text/html; charset=utf-8")
            elif path in ASSETS:
                name, kind = ASSETS[path]
                self._send(_ui_file(name), kind)
            elif path == "/nav.js":  # the language and its translator go first
                from finals_clipper import i18n

                script = i18n.script().encode() + _ui_file("nav.js")
                self._send(script, "text/javascript; charset=utf-8")
            elif path == "/api/status":
                self._json(status.status_payload())
            elif path == "/api/settings":
                self._json(status.settings_payload())
            elif path == "/api/preview.jpg":
                self._image(live.preview_jpeg() if live else None)
            elif path == "/api/capture.jpg":
                self._image(status.capture_frame())
            elif path.startswith("/api/roi/") and path.endswith(".jpg"):
                name = path.removeprefix("/api/roi/").removesuffix(".jpg")
                known = live is not None and name in list(EventType)
                self._image(live.crop_jpeg(EventType(name)) if live and known else None)
            elif path == "/api/cliplist":
                self._json(clips.listing())
            elif path == "/api/clip/keys":
                self._json(clips.keys(self._arg(q, "c")))
            elif path == "/clipfile":
                clip = clips.find(self._arg(q, "c"))
                self._file(clip, VIDEO_TYPES[clip.suffix.lower()])
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

        def _post(self, path: str, q: dict[str, str]) -> None:
            body = self._body()
            if path == "/api/clip/rename":
                self._json(clips.rename(self._arg(q, "c"), body.get("name")))
            elif path == "/api/clip/share":
                keys, clipboard = q.get("keys") == "1", q.get("clip") != "0"
                file, action = self._arg(q, "c"), self._arg(q, "do")
                self._json(clips.share(file, action, keys=keys, clipboard=clipboard))
            elif path == "/api/clips/copy":
                self._json(clips.copy_together(body.get("files", []), body.get("made", [])))
            elif path == "/api/reveal":
                self._json(clips.reveal(str(body.get("path") or "")))
            else:
                self._post_app(path, body)

        def _post_app(self, path: str, body: dict[str, Any]) -> None:
            """The settings, and what is done to the app itself."""
            try:
                if path == "/api/settings":
                    changes = body.get("changes")
                    if not isinstance(changes, dict):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "expected {changes: {...}}")
                    status.save_settings(changes)
                    self._json(status.settings_payload())
                elif path == "/api/settings/text":
                    text = body.get("text")
                    if not isinstance(text, str):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "expected {text: ...}")
                    status.save_config_text(text)
                    self._json(status.settings_payload())
                elif path == "/api/settings/autostart":
                    self._json({"autostart": status.set_autostart(bool(body.get("on")))})
                elif path == "/api/report":
                    self._json({"report": str(status.make_report(reveal=True))})
                elif path == "/api/restart":
                    status.request_restart()
                    self._json({"restarting": True})
                else:
                    raise ApiError(HTTPStatus.NOT_FOUND, "not found")
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                raise
            except (ValueError, OSError) as exc:  # SettingsError, a refused file or link
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from None

        def _delete(self, path: str, q: dict[str, str]) -> None:
            if path != "/api/clip":
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")
            self._json(clips.delete(self._arg(q, "c")))

        # --- helpers ------------------------------------------------------------------

        @staticmethod
        def _arg(q: dict[str, str], name: str) -> str:
            if name not in q:
                raise ApiError(HTTPStatus.BAD_REQUEST, f"missing {name}")
            return q[name]

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, f"invalid JSON: {exc}") from None
            if not isinstance(data, dict):
                raise ApiError(HTTPStatus.BAD_REQUEST, "expected a JSON object")
            return data

        def _json(self, data: object, status: HTTPStatus = HTTPStatus.OK) -> None:
            self._send(json.dumps(data).encode(), "application/json", status)

        def _image(self, data: bytes | None) -> None:
            if data is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "no picture")
            self._send(data, "image/jpeg")

        def _send(
            self,
            payload: bytes,
            content_type: str,
            status: HTTPStatus = HTTPStatus.OK,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _file(self, path: Path, content_type: str) -> None:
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
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if span:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = fh.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    return Handler


# Set by an app restarting itself, so that its pages find the new one at the same address.
RESTART_PORT_ENV = "FINALS_CLIPPER_PORT"


def start_server(clips: ClipLibrary, status: StatusApp, port: int = 0) -> ThreadingHTTPServer:
    """Create the server on 127.0.0.1 (port 0 = any free port); call `serve_forever` on it."""
    hosts: set[str] = set()  # filled in once the port is known; the handler reads it live

    class _Server(ThreadingHTTPServer):
        daemon_threads = True

    server = _Server(("127.0.0.1", port), make_handler(clips, status, hosts))
    real_port = server.server_address[1]
    hosts.update({f"127.0.0.1:{real_port}", f"localhost:{real_port}"})
    return server


def serve(
    clips: ClipLibrary,
    status: StatusApp,
    *,
    port: int = 0,
    open_browser: bool = True,
    open_path: str = "/",
    on_ready: Callable[[str], None] | None = None,
    foreground: Callable[[str], None] | None = None,
) -> None:
    """Serve until Ctrl+C, running the live detector meanwhile; opens `open_path` in a browser.

    `on_ready(base)` is told the address once the server listens. The server runs on a
    thread of its own; this one waits for Ctrl+C or `status.quit` (a restart from the
    settings page), or with `foreground`, runs `foreground(base)` (the tray icon, which
    returns on Quit or once `status.quit` is set). Then the app stops.
    """
    server = None
    again = os.environ.pop(RESTART_PORT_ENV, "")
    if port == 0 and again.isdigit():  # restarted from the settings page: the same address
        try:
            server = start_server(clips, status, int(again))
        except OSError:
            server = None
    if server is None:
        server = start_server(clips, status, port)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    status.port = server.server_address[1]
    print(f"Finals Clipper: {base}/  (Ctrl+C to stop)", flush=True)
    if on_ready is not None:
        on_ready(base)
    live, session = status.live, status.session
    if live is not None:
        live.start()
    if session is not None:
        session.start()
    if open_browser:
        webbrowser.open(base + open_path)
    thread = threading.Thread(target=server.serve_forever, name="web", daemon=True)
    thread.start()
    try:
        if foreground is None:
            while not status.quit.wait(0.5):  # a short wait, so that Ctrl+C gets through on Windows
                pass
        else:
            foreground(base)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        if live is not None:
            live.stop()
        if session is not None:
            session.stop()
        server.server_close()
