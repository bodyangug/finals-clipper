"""Local web server for the review page.

Binds to 127.0.0.1 only and checks the Host header, so other machines and web pages
(DNS rebinding) cannot reach it. Segment files are served only by the names recorded in
`review.json`, never by a path taken from the request.
"""

from __future__ import annotations

import json
import re
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from finals_clipper.events import EventType
from finals_clipper.review.store import (
    SCORES_FILE,
    SEGMENTS_DIR,
    SESSION_FILE,
    MissedMark,
    ReviewSession,
    Verdict,
    bin_scores,
    load_scores,
)

if TYPE_CHECKING:
    from pathlib import Path

MAX_BODY = 64 * 1024
CHUNK = 256 * 1024
_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


class ReviewApp:
    """State behind the page. Every change is written to review.json immediately."""

    def __init__(self, review_dir: Path) -> None:
        self.dir = review_dir
        self._session_path = review_dir / SESSION_FILE
        self.session = ReviewSession.load(self._session_path)
        scores_path = review_dir / SCORES_FILE
        self.scores = load_scores(scores_path) if scores_path.exists() else None
        self._lock = threading.Lock()

    def session_payload(self) -> dict[str, Any]:
        with self._lock:
            data = self.session.model_dump(mode="json")
        data["video"]["name"] = self.session.video.path.replace("\\", "/").rsplit("/", 1)[-1]
        return data

    def scores_payload(
        self, bins: int, start_s: float | None = None, end_s: float | None = None
    ) -> dict[str, Any]:
        """Max score per bin over `[start_s, end_s]` (the whole video by default)."""
        fps = self.session.settings.fps
        if self.scores is None or self.scores.size == 0:
            return {"bins": [], "start_s": 0.0, "bin_s": 0.0, **self._thresholds()}
        first = max(0, int((start_s or 0.0) * fps))
        last = self.scores.size if end_s is None else min(self.scores.size, int(end_s * fps) + 1)
        if last <= first:
            return {"bins": [], "start_s": first / fps, "bin_s": 0.0, **self._thresholds()}
        values = bin_scores(self.scores[first:last], bins)
        return {
            "bins": values,
            "start_s": first / fps,
            "bin_s": (last - first) / fps / len(values),
            **self._thresholds(),
        }

    def _thresholds(self) -> dict[str, float]:
        s = self.session.settings
        return {
            "candidate_threshold": s.candidate_threshold,
            "working_threshold": s.working_threshold,
        }

    def set_verdict(self, candidate_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            try:
                candidate = self.session.candidate(candidate_id)
            except KeyError:
                raise ApiError(HTTPStatus.NOT_FOUND, f"no candidate {candidate_id}") from None
            try:
                if "verdict" in body:
                    raw = body["verdict"]
                    candidate.verdict = None if raw is None else Verdict(raw)
                if "kills" in body:
                    candidate.kills = body["kills"]
            except (ValueError, ValidationError) as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from None
            self.session.save(self._session_path)
            return candidate.model_dump(mode="json")

    def add_missed(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            try:
                kind = body.get("kind") or self.session.settings.event
                mark = MissedMark(t=body["t"], kind=EventType(kind))
            except (KeyError, ValueError, ValidationError) as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, f"bad missed mark: {exc}") from None
            if mark.t > self.session.video.duration_s:
                raise ApiError(HTTPStatus.BAD_REQUEST, "time is past the end of the video")
            self.session.missed.append(mark)
            self.session.missed.sort(key=lambda m: m.t)
            self.session.save(self._session_path)
            return [m.model_dump(mode="json") for m in self.session.missed]

    def delete_missed(self, index: int) -> list[dict[str, Any]]:
        with self._lock:
            if not 0 <= index < len(self.session.missed):
                raise ApiError(HTTPStatus.NOT_FOUND, f"no missed mark #{index}")
            del self.session.missed[index]
            self.session.save(self._session_path)
            return [m.model_dump(mode="json") for m in self.session.missed]

    def segment_path(self, name: str) -> Path:
        if not any(c.segment == name for c in self.session.candidates):
            raise ApiError(HTTPStatus.NOT_FOUND, "unknown segment")
        path = self.dir / SEGMENTS_DIR / name
        if not path.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "segment file is missing; rescan the video")
        return path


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


def make_handler(app: ReviewApp, allowed_hosts: set[str]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FinalsClipperReview"

        def log_message(self, format: str, *args: Any) -> None:
            pass  # keep the console clean; errors are reported in responses

        # --- routing ------------------------------------------------------------------

        def do_GET(self) -> None:
            self._dispatch(self._get)

        def do_POST(self) -> None:
            self._dispatch(self._post)

        def do_DELETE(self) -> None:
            self._dispatch(self._delete)

        def _dispatch(self, route: Any) -> None:
            if self.headers.get("Host", "") not in allowed_hosts:
                self._json({"error": "forbidden host"}, HTTPStatus.FORBIDDEN)
                return
            url = urlsplit(self.path)
            try:
                route(url.path, parse_qs(url.query))
            except ApiError as exc:
                self._json({"error": str(exc)}, exc.status)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass  # the browser cancelled a video request; normal while seeking

        def _get(self, path: str, query: dict[str, list[str]]) -> None:
            if path == "/":
                page = resources.files("finals_clipper.review").joinpath("page.html")
                self._send(page.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/session":
                self._json(app.session_payload())
            elif path == "/api/scores":
                try:
                    bins = int(query.get("bins", ["1200"])[0])
                    start = float(query["start"][0]) if "start" in query else None
                    end = float(query["end"][0]) if "end" in query else None
                except ValueError:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "bad scores query") from None
                self._json(app.scores_payload(max(1, min(bins, 10000)), start, end))
            elif path.startswith("/segments/"):
                self._file(app.segment_path(path.removeprefix("/segments/")), "video/mp4")
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

        def _post(self, path: str, _query: dict[str, list[str]]) -> None:
            body = self._body()
            if m := re.fullmatch(r"/api/candidates/(\d+)", path):
                self._json(app.set_verdict(int(m.group(1)), body))
            elif path == "/api/missed":
                self._json(app.add_missed(body))
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

        def _delete(self, path: str, _query: dict[str, list[str]]) -> None:
            if m := re.fullmatch(r"/api/missed/(\d+)", path):
                self._json(app.delete_missed(int(m.group(1))))
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

        # --- helpers ------------------------------------------------------------------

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

        def _send(
            self, payload: bytes, content_type: str, status: HTTPStatus = HTTPStatus.OK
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


def start_server(app: ReviewApp, port: int = 0) -> ThreadingHTTPServer:
    """Create the server on 127.0.0.1 (port 0 = any free port); call `serve_forever` on it."""
    hosts: set[str] = set()  # filled in once the port is known; the handler reads it live

    class _Server(ThreadingHTTPServer):
        daemon_threads = True

    server = _Server(("127.0.0.1", port), make_handler(app, hosts))
    real_port = server.server_address[1]
    hosts.update({f"127.0.0.1:{real_port}", f"localhost:{real_port}"})
    return server


def serve(review_dir: Path, port: int = 0, open_browser: bool = True) -> None:
    app = ReviewApp(review_dir)
    server = start_server(app, port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    session = app.session
    print(
        f"review: {len(session.candidates)} candidates, {session.reviewed_count} reviewed\n"
        f"open {url}  (Ctrl+C to stop; answers are saved as you go)",
        flush=True,
    )
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
