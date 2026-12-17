"""The app's local web server: the status page, the recordings dashboard and the recording page.

Binds to 127.0.0.1 only and checks the Host header, so other machines and web pages
(DNS rebinding) cannot reach it. Requests that change anything must be JSON from the page's
own origin, which a form on another site cannot send.

Pages: `/` status (game, OBS, capture, live detector, clips), `/records` the recordings,
`/rec?r=` one recording (with its clips: `/clip?r=&c=`, and cutting them: POST `/api/clips`),
`/clips` every clip in the clip folder (`/api/cliplist`, `/clipfile?c=`; several together on
the clipboard: POST `/api/clips/copy`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from finals_clipper.events import EventType
from finals_clipper.media import MediaError
from finals_clipper.review.server import CHUNK, MAX_BODY, VIDEO_TYPES, ApiError, parse_range
from finals_clipper.ui.server import CLIP_TYPES, NotFoundError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from finals_clipper.review.server import LibraryApp
    from finals_clipper.ui.server import StatusApp

PAGES = {
    "/": ("finals_clipper.ui", "page.html"),
    "/records": ("finals_clipper.review", "library.html"),
    "/rec": ("finals_clipper.review", "page.html"),
    "/clips": ("finals_clipper.review", "clips.html"),
    "/settings": ("finals_clipper.ui", "settings.html"),
    "/about": ("finals_clipper.ui", "about.html"),
    "/welcome": ("finals_clipper.ui", "welcome.html"),
}

log = logging.getLogger(__name__)


def make_handler(
    app: LibraryApp, status: StatusApp | None, allowed_hosts: set[str]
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
            except NotFoundError:
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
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
            if path in PAGES:
                package, name = PAGES[path]
                if path == "/" and status is None:
                    package, name = PAGES["/records"]
                page = resources.files(package).joinpath(name)
                self._send(page.read_bytes(), "text/html; charset=utf-8")
            elif path == "/nav.js":  # the language and its translator go first
                from finals_clipper import i18n

                script = resources.files("finals_clipper.ui").joinpath("nav.js").read_bytes()
                self._send(i18n.script().encode() + script, "text/javascript; charset=utf-8")
            elif path == "/theme.css":
                sheet = resources.files("finals_clipper.ui").joinpath("theme.css")
                self._send(sheet.read_bytes(), "text/css; charset=utf-8")
            elif path in ("/logo.svg", "/favicon.svg"):
                logo = resources.files("finals_clipper.ui").joinpath("logo.svg")
                self._send(logo.read_bytes(), "image/svg+xml")
            elif path.startswith(
                ("/api/status", "/api/preview", "/api/roi/", "/api/obs", "/clips/", "/api/settings")
            ):
                self._status(path)
            elif path == "/api/library":
                self._json(app.library_payload())
            elif path == "/api/cliplist":
                self._json(app.all_clips())
            elif path == "/api/clip/keys":
                self._json(app.clip_keys(self._arg(q, "c")))
            elif path == "/clipfile":
                clip = app.clip_in_folder(self._arg(q, "c"))
                self._file(clip, VIDEO_TYPES.get(clip.suffix.lower(), "video/mp4"))
            elif path == "/api/rec":
                self._json(app.recording_payload(self._arg(q, "r")))
            elif path == "/api/scores":
                review = app.review(self._arg(q, "r"), self._arg(q, "kind"))
                try:
                    bins = int(q.get("bins", "1200"))
                    start = float(q["start"]) if "start" in q else None
                    end = float(q["end"]) if "end" in q else None
                except ValueError:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "bad scores query") from None
                self._json(review.scores_payload(max(1, min(bins, 10000)), start, end))
            elif path == "/thumb":
                video = app.recording(self._arg(q, "r"))
                try:
                    thumb = app.library.thumbnail(video)
                except MediaError:
                    raise ApiError(HTTPStatus.NOT_FOUND, "no preview") from None
                self._send(thumb.read_bytes(), "image/jpeg", cache=True)
            elif path == "/video":
                video = app.recording(self._arg(q, "r"))
                self._file(video, VIDEO_TYPES.get(video.suffix.lower(), "video/mp4"))
            elif path == "/clip":
                clip = app.clip_file(self._arg(q, "r"), self._arg(q, "c"))
                self._file(clip, VIDEO_TYPES.get(clip.suffix.lower(), "video/mp4"))
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

        def _status(self, path: str) -> None:
            if status is None:
                raise NotFoundError(path)
            live = status.live
            if path == "/api/status":
                self._json(status.status_payload())
            elif path == "/api/preview.jpg":
                self._image(live.preview_jpeg() if live else None)
            elif path == "/api/obs.jpg":
                self._image(status.obs_frame())
            elif path.startswith("/api/roi/") and path.endswith(".jpg"):
                try:
                    kind = EventType(path.removeprefix("/api/roi/").removesuffix(".jpg"))
                except ValueError:
                    raise NotFoundError(path) from None
                self._image(live.crop_jpeg(kind) if live else None)
            elif path.startswith("/clips/"):
                clip = status.clip_file(unquote(path.removeprefix("/clips/")))
                self._file(clip, CLIP_TYPES[clip.suffix])
            elif path == "/api/settings":
                self._json(status.settings_payload())
            elif path == "/api/settings/obs-setup":
                try:
                    self._json({"obs_setup": status.obs_setup_state()})
                except ValueError as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from None
            else:
                raise NotFoundError(path)

        def _settings_post(self, path: str, body: dict[str, Any]) -> None:
            if status is None:
                raise NotFoundError(path)
            try:
                if path == "/api/settings":
                    changes = body.get("changes")
                    if not isinstance(changes, dict):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "expected {changes: {...}}")
                    status.save_settings(changes)
                elif path == "/api/settings/text":
                    text = body.get("text")
                    if not isinstance(text, str):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "expected {text: ...}")
                    status.save_config_text(text)
                elif path == "/api/settings/obs-password":
                    password = body.get("password")
                    if not isinstance(password, str):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "expected {password: ...}")
                    self._json({"obs_password": status.set_obs_password(password)})
                    return
                elif path == "/api/settings/obs-setup":
                    self._json({"obs_setup": status.setup_obs()})
                    return
                elif path == "/api/settings/autostart":
                    self._json({"autostart": status.set_autostart(bool(body.get("on")))})
                    return
                elif path == "/api/report":
                    self._json({"report": str(status.make_report(reveal=True))})
                    return
                elif path == "/api/restart":
                    status.request_restart()
                    self._json({"restarting": True})
                    return
                else:
                    raise NotFoundError(path)
            except (ValueError, OSError) as exc:  # SettingsError, a refused variable or link
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from None
            self._json(status.settings_payload())

        def _post(self, path: str, q: dict[str, str]) -> None:
            body = self._body()
            if path.startswith(("/api/settings", "/api/restart", "/api/report")):
                self._settings_post(path, body)
                return
            if path in ("/api/scan", "/api/repair", "/api/clips"):
                self._json(app.start(self._arg(q, "r"), path.removeprefix("/api/")))
            elif path == "/api/candidate":
                review = app.review(self._arg(q, "r"), self._arg(q, "kind"))
                try:
                    cid = int(self._arg(q, "id"))
                except ValueError:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "bad candidate id") from None
                self._json(review.set_verdict(cid, body))
            elif path == "/api/missed":
                review = app.review(self._arg(q, "r"), self._arg(q, "kind"))
                self._json(review.add_missed(body))
            elif path == "/api/clip/rename":
                self._json(app.rename_clip(self._arg(q, "c"), body))
            elif path == "/api/clip/share":
                keys, clipboard = q.get("keys") == "1", q.get("clip") != "0"
                self._json(
                    app.share_clip(
                        self._arg(q, "c"), self._arg(q, "do"), keys=keys, clipboard=clipboard
                    )
                )
            elif path == "/api/clips/copy":
                self._json(app.copy_clips(body))
            elif path == "/api/reveal":
                self._json(app.reveal_file(str(body.get("path") or "")))
            elif path == "/api/rec/rename":
                self._json(app.rename_recording(self._arg(q, "r"), body))
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

        def _delete(self, path: str, q: dict[str, str]) -> None:
            if path == "/api/missed":
                review = app.review(self._arg(q, "r"), self._arg(q, "kind"))
                try:
                    index = int(self._arg(q, "i"))
                except ValueError:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "bad index") from None
                self._json(review.delete_missed(index))
            elif path == "/api/clip":
                self._json(app.delete_clip(self._arg(q, "c")))
            elif path == "/api/rec":
                self._json(app.delete_recording(self._arg(q, "r")))
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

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
                raise NotFoundError("image")
            self._send(data, "image/jpeg")

        def _send(
            self,
            payload: bytes,
            content_type: str,
            status: HTTPStatus = HTTPStatus.OK,
            *,
            cache: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            # A preview's URL names the recording, not the frame: keep it a few minutes only.
            self.send_header("Cache-Control", "private, max-age=300" if cache else "no-store")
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


def start_server(
    app: LibraryApp, status: StatusApp | None = None, port: int = 0
) -> ThreadingHTTPServer:
    """Create the server on 127.0.0.1 (port 0 = any free port); call `serve_forever` on it."""
    hosts: set[str] = set()  # filled in once the port is known; the handler reads it live

    class _Server(ThreadingHTTPServer):
        daemon_threads = True

    server = _Server(("127.0.0.1", port), make_handler(app, status, hosts))
    real_port = server.server_address[1]
    hosts.update({f"127.0.0.1:{real_port}", f"localhost:{real_port}"})
    return server


def serve(
    app: LibraryApp,
    status: StatusApp | None = None,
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
            server = start_server(app, status, int(again))
        except OSError:
            server = None
    if server is None:
        server = start_server(app, status, port)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    if status is not None:
        status.port = server.server_address[1]
    print(f"Finals Clipper: {base}/  (Ctrl+C to stop)", flush=True)
    if on_ready is not None:
        on_ready(base)
    live = status.live if status else None
    session = status.session if status else None
    if live is not None:
        live.start()
    if session is not None:
        session.start()
    if open_browser:
        webbrowser.open(base + open_path)
    quit = status.quit if status is not None else threading.Event()
    thread = threading.Thread(target=server.serve_forever, name="web", daemon=True)
    thread.start()
    try:
        if foreground is None:
            while not quit.wait(0.5):  # a short wait, so that Ctrl+C gets through on Windows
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
        if status is not None:
            status.obs.close()
        server.server_close()


def recording_path(key: str) -> str:
    return f"/rec?r={quote(key)}"
