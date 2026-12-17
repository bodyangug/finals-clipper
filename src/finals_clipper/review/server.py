"""State behind the recordings dashboard and the recording page (served by `web.py`).

Recordings are addressed only by their place in the dashboard's list (folder number and file
name), never by a path from the request.
"""

from __future__ import annotations

import re
import threading
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from finals_clipper.events import EventType
from finals_clipper.review.store import (
    SCORES_FILE,
    SESSION_FILE,
    MissedMark,
    ReviewSession,
    Verdict,
    bin_scores,
    load_scores,
    review_dir_for,
)

if TYPE_CHECKING:
    from pathlib import Path

    from finals_clipper.review.library import Library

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


def _name(body: dict[str, Any]) -> str:
    name = body.get("name")
    if not isinstance(name, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, 'expected {"name": "..."}')
    return name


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


VIDEO_TYPES = {".mp4": "video/mp4", ".mkv": "video/x-matroska"}


class LibraryApp:
    """The dashboard's state: the library, plus one ReviewApp per scanned (recording, kind)."""

    def __init__(self, library: Library) -> None:
        self.library = library
        self._reviews: dict[tuple[Path, EventType], ReviewApp] = {}
        self._lock = threading.Lock()
        library.on_change = self.forget

    def forget(self, path: Path) -> None:
        """Drop cached sessions of a recording a job has just rewritten."""
        with self._lock:
            for key in [k for k in self._reviews if k[0] == path]:
                del self._reviews[key]

    def recording(self, key: str) -> Path:
        folder, _, name = key.partition("/")
        try:
            return self.library.resolve(int(folder), name)
        except (KeyError, ValueError):
            raise ApiError(HTTPStatus.NOT_FOUND, f"no recording {key!r}") from None

    def review(self, key: str, kind: str) -> ReviewApp:
        path = self.recording(key)
        try:
            event = EventType(kind)
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"unknown event kind {kind!r}") from None
        with self._lock:
            app = self._reviews.get((path, event))
            if app is None:
                directory = review_dir_for(path, event)
                if not (directory / SESSION_FILE).exists():
                    raise ApiError(HTTPStatus.NOT_FOUND, f"{kind} is not scanned yet")
                try:
                    app = ReviewApp(directory)
                except ValueError as exc:
                    raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
                self._reviews[(path, event)] = app
            return app

    def library_payload(self) -> dict[str, Any]:
        try:
            disk = self.library.disk()
        except Exception as exc:  # a missing config: the page says so elsewhere
            disk = {"error": str(exc)}
        return {
            "dirs": [str(d) for d in self.library.dirs],
            "recordings": self.library.listing(),
            "disk": disk,
        }

    def delete_recording(self, key: str) -> dict[str, Any]:
        path = self.recording(key)
        try:
            return self.library.delete_recording(path)
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
        except OSError as exc:  # open in a player, say
            raise ApiError(
                HTTPStatus.CONFLICT, f"не удалось удалить: {exc.strerror or exc}"
            ) from None

    def recording_payload(self, key: str) -> dict[str, Any]:
        path = self.recording(key)
        folder = int(key.partition("/")[0])
        data = self.library.entry(folder, path)
        sessions: dict[str, Any] = {}
        for kind in data["kinds"]:
            try:
                sessions[kind] = self.review(key, kind).session_payload()
            except ApiError:
                continue
        data["sessions"] = sessions
        try:
            data["clips"] = self.library.clips(path)
        except Exception as exc:  # a missing or broken config must not hide the recording
            data["clips"], data["clips_error"] = [], str(exc)
        return data

    def all_clips(self) -> dict[str, Any]:
        try:
            return self.library.all_clips()
        except Exception as exc:  # a missing or broken config: say so on the page
            return {"dir": "", "clips": [], "total_size": 0, "error": str(exc)}

    def clip_in_folder(self, file: str) -> Path:
        try:
            return self.library.clip_in_folder(file)
        except KeyError:
            raise ApiError(HTTPStatus.NOT_FOUND, f"no clip {file!r}") from None

    def delete_clip(self, file: str) -> dict[str, Any]:
        try:
            self.library.delete_clip(file)
        except KeyError:
            raise ApiError(HTTPStatus.NOT_FOUND, f"no clip {file!r}") from None
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
        except OSError as exc:  # open in a player, say
            raise ApiError(
                HTTPStatus.CONFLICT, f"не удалось удалить: {exc.strerror or exc}"
            ) from None
        return {"deleted": file}

    def clip_keys(self, file: str) -> dict[str, Any]:
        """A clip's keys for the player to draw over it ([] when it has none)."""
        from finals_clipper.key_overlay import drawing

        clip = self.clip_in_folder(file)
        return {
            "changes": self.library.clip_keys(clip),
            "position": self.library.keys_position(),
            "drawing": drawing(),
        }

    def share_clip(
        self, file: str, action: str, *, keys: bool = False, clipboard: bool = True
    ) -> dict[str, Any]:
        """Show a clip in Explorer, put it on the clipboard, or make its Discord copy (which
        then goes on the clipboard: Ctrl+V in Discord attaches it; not with `clipboard` off,
        when the page makes several and puts them there together)."""
        from finals_clipper import share

        clip = self.clip_in_folder(file)
        from finals_clipper.i18n import tr

        caption = tr(self.library.share_caption())  # the default one in the player's language
        try:
            if action == "reveal":
                share.reveal(clip)
                return {"path": str(clip)}
            if action == "copy":
                share.copy_file(clip, caption)
                return {"path": str(clip), "copied": True, "size": clip.stat().st_size}
            if action == "discord":
                folder = self.library.clip_dir() / share.DISCORD_FOLDER
                changes = self.library.clip_keys(clip) if keys else []
                overlay = share.Keys(changes, self.library.keys_position()) if changes else None
                made = share.for_discord(clip, folder, keys=overlay)
                copied = clipboard
                try:
                    if clipboard:
                        share.copy_file(made, caption)
                except (share.ShareError, OSError):
                    copied = False
                return {"path": str(made), "copied": copied, "size": made.stat().st_size}
        except share.ShareError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
        except OSError as exc:
            raise ApiError(HTTPStatus.CONFLICT, f"не получилось: {exc.strerror or exc}") from None
        raise ApiError(HTTPStatus.BAD_REQUEST, f"unknown action {action!r}")

    def copy_clips(self, body: dict[str, Any]) -> dict[str, Any]:
        """Several clips on the clipboard together: `files` are clips of the folder (as the
        list names them), `made` the Discord copies the page just made of them."""
        from finals_clipper import share
        from finals_clipper.i18n import tr
        from finals_clipper.paths import within

        files, made = body.get("files", []), body.get("made", [])
        if not isinstance(files, list) or not isinstance(made, list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "files and made are lists")
        paths = [self.clip_in_folder(str(f)) for f in files]
        for one in made:
            target = within(self.library.clip_dir(), str(one))
            if target is None or not target.is_file():
                raise ApiError(HTTPStatus.NOT_FOUND, "no such file")
            paths.append(target)
        if not paths:
            raise ApiError(HTTPStatus.BAD_REQUEST, "nothing to copy")
        try:
            share.copy_files(paths, tr(self.library.share_caption()))
        except share.ShareError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
        return {"copied": len(paths), "size": sum(p.stat().st_size for p in paths)}

    def reveal_file(self, path: str) -> dict[str, Any]:
        """Explorer at a file this app made for sharing (a Discord copy)."""
        from finals_clipper import share
        from finals_clipper.paths import within

        target = within(self.library.clip_dir(), path)
        if target is None or not target.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "no such file")
        share.reveal(target)
        return {"path": str(target)}

    def rename_clip(self, file: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.library.rename_clip(file, _name(body))
        except KeyError:
            raise ApiError(HTTPStatus.NOT_FOUND, f"no clip {file!r}") from None
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
        except OSError as exc:  # open in a player, say
            raise ApiError(
                HTTPStatus.CONFLICT, f"не удалось переименовать: {exc.strerror or exc}"
            ) from None

    def rename_recording(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        path = self.recording(key)
        try:
            target = self.library.rename_recording(path, _name(body))
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
        except OSError as exc:
            raise ApiError(
                HTTPStatus.CONFLICT, f"не удалось переименовать: {exc.strerror or exc}"
            ) from None
        folder = key.partition("/")[0]
        return {"key": f"{folder}/{target.name}", "name": target.name}

    def clip_file(self, key: str, file: str) -> Path:
        path = self.recording(key)
        try:
            return self.library.clip_file(path, file)
        except KeyError:
            raise ApiError(HTTPStatus.NOT_FOUND, f"no clip {file!r}") from None

    def start(self, key: str, action: str) -> dict[str, Any]:
        path = self.recording(key)
        try:
            return self.library.start(path, action)
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
