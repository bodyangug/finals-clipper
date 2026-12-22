"""The clips page's side of the clip folder: list, play, rename, delete and share clips.

Clips are addressed by their path inside the clip folder, and only files a sidecar JSON
describes are touched: nothing else on the disk can be read or changed from a request.
"""

from __future__ import annotations

import contextlib
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from finals_clipper import share
from finals_clipper.clip_files import CLIP_SUFFIXES, ClipSidecar, read_sidecars
from finals_clipper.encode import folder_lock
from finals_clipper.i18n import tr
from finals_clipper.naming import clean_stem, free_name, move, remove
from finals_clipper.paths import inside, within

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from finals_clipper.config import AppConfig


class ApiError(Exception):
    """What a request asked for cannot be done; the message is shown on the page."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


@contextlib.contextmanager
def _answered(what: str) -> Iterator[None]:
    """A refusal (ValueError) or a file in use (OSError) as an answer for the page."""
    try:
        yield
    except (ValueError, share.ShareError) as exc:
        raise ApiError(HTTPStatus.CONFLICT, str(exc)) from None
    except OSError as exc:  # open in a player, say
        raise ApiError(HTTPStatus.CONFLICT, f"{what}: {exc.strerror or exc}") from None


class ClipLibrary:
    """The clip folder; without a config (it has errors) there is nothing in it."""

    def __init__(self, config: AppConfig | None, output_dir: Path | None = None) -> None:
        self._clip = config.clip if config else None
        self._dir = output_dir or (self._clip.output_dir if self._clip else None)

    @property
    def dir(self) -> Path:
        if self._dir is None:
            raise ApiError(HTTPStatus.CONFLICT, "сначала исправьте config.toml")
        return self._dir

    @property
    def keys_position(self) -> str:
        return self._clip.keys_position if self._clip else "middle-left"

    @property
    def share_caption(self) -> str:
        """What goes on the clipboard next to a shared clip ("": nothing)."""
        return tr(self._clip.share_caption) if self._clip else ""

    # --- reading ---------------------------------------------------------------------------

    def listing(self) -> dict[str, Any]:
        """Every clip in the folder, best first."""
        if self._dir is None:
            error = "сначала исправьте config.toml"
            return {"dir": "", "clips": [], "total_size": 0, "error": error}
        clips: list[dict[str, Any]] = []
        for sidecar_path, sidecar in read_sidecars(self._dir):
            clip = sidecar_path.with_name(sidecar.clip)
            if not clip.is_file():
                continue
            clips.append(
                {
                    "file": clip.relative_to(self._dir).as_posix(),
                    "name": clip.name,
                    "title": sidecar.title,
                    "score": sidecar.score,
                    "counts": {kind.value: n for kind, n in sidecar.counts.items()},
                    "recorded_at": sidecar.recorded_at.isoformat(timespec="seconds"),
                    "created_at": sidecar.created_at.isoformat(timespec="seconds"),
                    "duration_s": round(sidecar.source_end_s - sidecar.source_start_s, 2),
                    "size": clip.stat().st_size,
                    # The key overlay can go over it (not if it is in the video already).
                    "keys": bool(sidecar.inputs) and not sidecar.keys_burned,
                    "events": [
                        {"kind": e.kind.value, "t": round(e.t_s, 2)} for e in sidecar.events
                    ],
                }
            )
        clips.sort(key=lambda c: (-c["score"], c["recorded_at"]))
        return {"dir": str(self._dir), "clips": clips, "total_size": sum(c["size"] for c in clips)}

    def find(self, file: str) -> Path:
        """A clip by its path in the folder, if a sidecar describes it; 404 for anything else."""
        clip = inside(self.dir, file)
        if clip is not None and clip.suffix.lower() in CLIP_SUFFIXES and clip.is_file():
            with contextlib.suppress(ValidationError, OSError):
                if _sidecar(clip).clip == clip.name:
                    return clip
        raise ApiError(HTTPStatus.NOT_FOUND, f"no clip {file!r}")

    def _held_keys(self, clip: Path) -> list[tuple[float, str, bool]]:
        """The keys held during a clip; [] if it has none, or has them in its video already."""
        sidecar = _sidecar(clip)
        return [] if sidecar.keys_burned else list(sidecar.inputs or [])

    def keys(self, file: str) -> dict[str, Any]:
        """A clip's keys for the player to draw over it ([] when it has none)."""
        from finals_clipper.key_overlay import drawing

        return {
            "changes": self._held_keys(self.find(file)),
            "position": self.keys_position,
            "drawing": drawing(),
        }

    # --- changing --------------------------------------------------------------------------

    @contextlib.contextmanager
    def _still(self) -> Iterator[None]:
        """Hold the folder against a re-encoding pass, which rewrites clips by name."""
        with folder_lock(self.dir) as mine:
            if not mine:
                raise ValueError("сейчас клипы сжимаются: попробуйте, когда сжатие закончится")
            yield

    def delete(self, file: str) -> dict[str, Any]:
        """Delete a clip and its sidecar."""
        clip = self.find(file)
        with _answered("не удалось удалить"), self._still():
            remove(clip)
            clip.with_suffix(".json").unlink(missing_ok=True)
        return {"deleted": file}

    def rename(self, file: str, name: object) -> dict[str, Any]:
        """Give a clip a name of one's own: the file and its sidecar are renamed, and the
        sidecar keeps the name as the clip's title."""
        if not isinstance(name, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, 'expected {"name": "..."}')
        clip = self.find(file)
        with _answered("не удалось переименовать"):
            stem = clean_stem(name, clip.suffix)
            target = clip.with_name(stem + clip.suffix)
            sidecar_path, new_sidecar = clip.with_suffix(".json"), target.with_suffix(".json")
            if not free_name(target, clip) or not free_name(new_sidecar, sidecar_path):
                raise ValueError(f"клип {target.name} уже есть")
            with self._still():
                sidecar = _sidecar(clip)
                if target != clip:
                    move(clip, target)
                renamed = sidecar.model_copy(update={"clip": target.name, "title": stem})
                try:
                    renamed.save(new_sidecar)
                except OSError:
                    move(target, clip)  # without its sidecar it would drop out of the list
                    raise
                if new_sidecar.name != sidecar_path.name:
                    sidecar_path.unlink(missing_ok=True)
        relative = target.relative_to(self.dir).as_posix()
        return {"file": relative, "name": target.name, "title": stem}

    # --- sharing ---------------------------------------------------------------------------

    def share(
        self, file: str, action: str, *, keys: bool = False, clipboard: bool = True
    ) -> dict[str, Any]:
        """Show a clip in Explorer, put it on the clipboard, or make its Discord copy (which
        then goes on the clipboard: Ctrl+V in Discord attaches it; not with `clipboard` off,
        when the page makes several and puts them there together)."""
        clip = self.find(file)
        with _answered("не получилось"):
            if action == "reveal":
                share.reveal(clip)
                return {"path": str(clip)}
            if action == "copy":
                share.copy_file(clip, self.share_caption)
                return {"path": str(clip), "copied": True, "size": clip.stat().st_size}
            if action == "discord":
                changes = self._held_keys(clip) if keys else []
                overlay = share.Keys(changes, self.keys_position) if changes else None
                made = share.for_discord(clip, self.dir / share.DISCORD_FOLDER, keys=overlay)
                copied = clipboard
                if clipboard:
                    try:
                        share.copy_file(made, self.share_caption)
                    except (share.ShareError, OSError):
                        copied = False
                return {"path": str(made), "copied": copied, "size": made.stat().st_size}
        raise ApiError(HTTPStatus.BAD_REQUEST, f"unknown action {action!r}")

    def copy_together(self, files: object, made: object) -> dict[str, Any]:
        """Several clips on the clipboard at once: `files` are clips of the folder (as the
        list names them), `made` the Discord copies the page just made of them."""
        if not isinstance(files, list) or not isinstance(made, list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "files and made are lists")
        paths = [self.find(str(f)) for f in files] + [self._made(str(one)) for one in made]
        if not paths:
            raise ApiError(HTTPStatus.BAD_REQUEST, "nothing to copy")
        with _answered("не получилось"):
            share.copy_files(paths, self.share_caption)
        return {"copied": len(paths), "size": sum(p.stat().st_size for p in paths)}

    def reveal(self, path: str) -> dict[str, Any]:
        """Explorer at a file this app made for sharing (a Discord copy)."""
        target = self._made(path)
        with _answered("не получилось"):
            share.reveal(target)
        return {"path": str(target)}

    def _made(self, path: str) -> Path:
        target = within(self.dir, path)
        if target is None or not target.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "no such file")
        return target


def _sidecar(clip: Path) -> ClipSidecar:
    return ClipSidecar.model_validate_json(clip.with_suffix(".json").read_bytes())
