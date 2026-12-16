"""The recordings dashboard: which recordings there are; scanning, repairing and cutting them.

A recording is reviewed per event kind, as before: `<stem>.<kind>.review/review.json` next
to the video, the format `eval` reads. The dashboard scans every configured kind in one pass
over the video and shows them together.

Long work (a scan takes minutes, a repair copies the whole file, cutting a reviewed recording
copies its moments into clips) runs on one background thread, a job at a time; the page polls
for progress.
"""

from __future__ import annotations

import contextlib
import hashlib
import queue
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from finals_clipper.encode import folder_lock
from finals_clipper.events import EventType
from finals_clipper.media import MediaError, probe, remux, render_thumbnail
from finals_clipper.naming import clean_stem, free_name, move, remove
from finals_clipper.paths import inside
from finals_clipper.process import (
    ClipSidecar,
    clips_from,
    not_own_reader,
    read_sidecars,
    recording_start,
    same_path,
    score_tracks,
)
from finals_clipper.review.cut import cut_reviewed, load_reviewed
from finals_clipper.review.scan import ScanOptions, build_session, write_session
from finals_clipper.review.store import (
    SESSION_FILE,
    ReviewSession,
    carry_over,
    review_dir_for,
)
from finals_clipper.storage import VIDEO_SUFFIXES, delete_recording, review_state

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    import numpy as np
    from numpy.typing import NDArray

    from finals_clipper.config import AppConfig
    from finals_clipper.media import VideoInfo
    from finals_clipper.process import ClipResult

WRITING_S = 20.0  # a file changed this recently is still being recorded
BROKEN_DIR = "broken"  # where a repair moves the cut-off original
ACTIONS = ("scan", "repair", "clips")

Progress = Callable[[str, float, float], None]


# --- scanning ---------------------------------------------------------------------------


def scan_recording(
    video: Path,
    config: AppConfig,
    kinds: Sequence[EventType] | None = None,
    *,
    progress: Progress | None = None,
    now: Callable[[], datetime] = datetime.now,
) -> dict[EventType, ReviewSession]:
    """Scan every kind in one decode and write a review session per kind.

    Answers from an earlier scan of the same recording are carried over (the old file is
    kept as `review.<time>.json`). Events whose popup appeared while the death bar was up
    are flagged `dead`.
    """
    report = progress or (lambda stage, done, total: None)
    chosen = list(kinds) if kinds else list(config.detection)
    if not chosen:
        raise ValueError("no event types in [detection]")
    info = probe(video)
    fps = config.review.fps
    tracks = score_tracks(
        video,
        info,
        config,
        chosen,
        fps=fps,
        hwaccel=config.review.hwaccel,
        threads=config.review.scan_threads,
        on_frame=lambda t: report("scan", t, info.duration_s),
    )
    sessions = save_scan(video, info, tracks, config, fps=fps, now=now)
    report("done", 1, 1)
    return sessions


def save_scan(
    video: Path,
    info: VideoInfo,
    tracks: dict[EventType, NDArray[np.float32]],
    config: AppConfig,
    *,
    fps: float,
    now: Callable[[], datetime] = datetime.now,
) -> dict[EventType, ReviewSession]:
    """Write a review session per kind from score tracks already computed.

    `scan_recording` uses it, and so does session mode: the pass that cuts a match's clips
    also leaves the recording scanned, ready to review on the recordings page.
    """
    not_own = _not_own_reader(video, info, config)
    sessions: dict[EventType, ReviewSession] = {}
    for kind, track in tracks.items():
        options = ScanOptions.from_config(config, kind, fps=fps, hwaccel=config.review.hwaccel)
        session = build_session(video, info, track, options, _dead_flag(not_own, kind))
        out = review_dir_for(video, kind)
        old_file = out / SESSION_FILE
        if old_file.exists():
            try:
                previous = ReviewSession.load(old_file)
            except ValueError:
                previous = None
            backup = old_file.with_name(f"review.{now():%Y%m%d-%H%M%S}.json")
            old_file.replace(backup)
            if previous is not None and previous.video.path == session.video.path:
                carry_over(previous, session)
        write_session(out, session, track)
        sessions[kind] = session
    return sessions


def _dead_flag(
    not_own: Callable[[EventType, float], bool], kind: EventType
) -> Callable[[float], bool]:
    return lambda t: not_own(kind, t)


def _not_own_reader(
    video: Path, info: VideoInfo, config: AppConfig
) -> Callable[[EventType, float], bool]:
    """Flags an event `dead` when it is not the player's own (see `process.gate_dead`)."""
    if not config.player_state.gate_while_dead:
        return lambda kind, t: False
    return not_own_reader(video, info, config)


def repair_recording(
    video: Path, *, progress: Progress | None = None, duration_s: float = 0.0
) -> Path:
    """Remux a cut-off recording so players can seek in it; returns where the original went.

    The repaired copy takes the original's name (its reviews stay attached); the original
    moves to a `broken/` folder next to it, for the user to delete once satisfied.
    """
    report = progress or (lambda stage, done, total: None)
    size = video.stat().st_size
    free = shutil.disk_usage(video.parent).free
    if free < size * 1.05:
        raise ValueError(
            f"not enough free space: need {size / 1e9:.1f} GB, have {free / 1e9:.1f} GB"
        )
    tmp = video.with_name(f"{video.stem}.repairing{video.suffix}")
    remux(video, tmp, duration_s=duration_s, progress=lambda t: report("repair", t, duration_s))
    fixed = probe(tmp, measure_cut_off=False)
    if fixed.cut_off or fixed.duration_s <= 0:
        tmp.unlink(missing_ok=True)
        raise MediaError(f"the remuxed copy of {video.name} still has no length")
    broken = video.parent / BROKEN_DIR
    broken.mkdir(exist_ok=True)
    target = broken / video.name
    video.replace(target)
    tmp.replace(video)
    report("done", 1, 1)
    return target


# --- jobs -------------------------------------------------------------------------------


@dataclass(slots=True)
class Job:
    action: str  # one of ACTIONS
    state: str = "queued"  # queued | running | done | error
    stage: str = ""
    done: float = 0.0
    total: float = 0.0
    error: str | None = None
    finished_at: float | None = None
    result: dict[str, int] | None = None  # clips: how many were cut, kept, replaced

    def payload(self) -> dict[str, Any]:
        share = self.done / self.total if self.total > 0 else 0.0
        return {
            "action": self.action,
            "state": self.state,
            "stage": self.stage,
            "share": round(min(1.0, share), 3),
            "error": self.error,
            "result": self.result,
        }


@dataclass(slots=True)
class _Probe:
    key: tuple[int, int]  # size, mtime_ns
    info: VideoInfo | None
    error: str | None


@dataclass(slots=True)
class Library:
    """Recordings in the configured folders, their review state and background jobs."""

    dirs: list[Path]
    config: Callable[[], AppConfig]
    scanner: Callable[..., dict[EventType, ReviewSession]] = scan_recording
    repairer: Callable[..., Path] = repair_recording
    prober: Callable[..., VideoInfo] = probe
    clock: Callable[[], float] = time.time
    _jobs: dict[Path, Job] = field(default_factory=dict)
    _probes: dict[Path, _Probe] = field(default_factory=dict)
    _queue: queue.Queue[tuple[Path, Job]] = field(default_factory=queue.Queue)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _worker: threading.Thread | None = None
    on_change: Callable[[Path], None] | None = None  # a job rewrote this recording's files
    cache_dir: Path | None = None  # preview frames; None: no previews
    thumbnailer: Callable[[Path, float, Path], None] = render_thumbnail
    cutter: Callable[..., list[ClipResult]] = cut_reviewed
    output_dir: Path | None = None  # clip folder; None: the config's clip.output_dir
    _thumb_lock: threading.Lock = field(default_factory=threading.Lock)

    # --- listing ----------------------------------------------------------------------

    def recordings(self) -> list[tuple[int, Path]]:
        """`(folder index, path)` of every video directly inside the folders, newest first."""
        found: list[tuple[int, Path]] = []
        for i, folder in enumerate(self.dirs):
            if not folder.is_dir():
                continue
            for p in folder.iterdir():
                if (
                    p.suffix.lower() in VIDEO_SUFFIXES
                    and p.is_file()
                    and ".repairing" not in p.name
                ):
                    found.append((i, p))
        found.sort(key=lambda item: item[1].stat().st_mtime, reverse=True)
        return found

    def resolve(self, folder: int, name: str) -> Path:
        """The recording `name` in folder number `folder`; KeyError for anything else."""
        if not 0 <= folder < len(self.dirs) or any(c in name for c in "/\\:\0"):
            raise KeyError(name)
        path = self.dirs[folder] / name
        if path.suffix.lower() not in VIDEO_SUFFIXES or not path.is_file():
            raise KeyError(name)
        return path

    def info(self, path: Path) -> tuple[VideoInfo | None, str | None]:
        """Probe result, cached until the file changes. Never measures a cut-off file."""
        st = path.stat()
        key = (st.st_size, st.st_mtime_ns)
        with self._lock:
            cached = self._probes.get(path)
        if cached is None or cached.key != key:
            try:
                cached = _Probe(key, self.prober(path, measure_cut_off=False), None)
            except MediaError as exc:
                cached = _Probe(key, None, str(exc))
            with self._lock:
                self._probes[path] = cached
        return cached.info, cached.error

    def entry(self, folder: int, path: Path) -> dict[str, Any]:
        st = path.stat()
        info, error = self.info(path)
        duration = info.duration_s if info else 0.0
        return {
            "key": f"{folder}/{path.name}",
            "folder": str(self.dirs[folder]),
            "name": path.name,
            "size": st.st_size,
            "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            "recorded_at": recording_start(path, duration).isoformat(timespec="seconds"),
            "duration_s": duration,
            "width": info.width if info else None,
            "height": info.height if info else None,
            "cut_off": bool(info and info.cut_off),
            "writing": self.clock() - st.st_mtime < WRITING_S,
            "error": error,
            "kinds": (kinds := self.review_summary(path)),
            "job": self.job(path),
            "delete_at": self._delete_at(st.st_mtime, kinds),
        }

    def _delete_at(self, mtime: float, kinds: dict[str, Any]) -> str | None:
        """When old-recording clean-up deletes it (`storage.py`): scanned and not reviewed."""
        days = self.config().storage.keep_days
        reviewed = any("error" in s or s.get("reviewed") or s.get("missed") for s in kinds.values())
        if days <= 0 or not kinds or reviewed:
            return None
        when = datetime.fromtimestamp(mtime) + timedelta(days=days)
        return when.isoformat(timespec="minutes")

    def review_summary(self, path: Path) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        for kind in self.config().detection:
            file = review_dir_for(path, kind) / SESSION_FILE
            if not file.exists():
                continue
            try:
                s = ReviewSession.load(file)
            except ValueError as exc:
                summary[kind.value] = {"error": str(exc)}
                continue
            summary[kind.value] = {
                "candidates": len(s.candidates),
                "reviewed": s.reviewed_count,
                "missed": len(s.missed),
                "dead": sum(1 for c in s.candidates for e in c.events if e.dead),
                "scanned_at": s.created_at.isoformat(timespec="seconds"),
            }
        return summary

    def preview_time(self, path: Path) -> float:
        """Where to take the preview: the surest own kill if scanned, else a third in."""
        best: tuple[int, float, float] | None = None
        for rank, kind in enumerate(self.config().detection):
            file = review_dir_for(path, kind) / SESSION_FILE
            if not file.exists():
                continue
            try:
                session = ReviewSession.load(file)
            except ValueError:
                continue
            for c in session.candidates:
                for e in c.events:
                    key = (-rank, e.confidence, e.t)
                    if not e.dead and (best is None or key[:2] > best[:2]):
                        best = key
        if best is not None:
            return best[2] + 0.6  # the popup has faded in
        info, _ = self.info(path)
        length = info.duration_s if info else 0.0
        return length / 3 if length > 0 else 20.0

    def thumbnail(self, path: Path) -> Path:
        """A cached JPEG preview of the recording; MediaError if no frame can be read."""
        if self.cache_dir is None:
            raise MediaError("previews are off")
        st = path.stat()
        at = round(self.preview_time(path), 1)
        digest = hashlib.sha1(
            f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{at}".encode()
        ).hexdigest()[:16]
        dest = self.cache_dir / "thumbs" / f"{digest}.jpg"
        with self._thumb_lock:  # one ffmpeg at a time: a page asks for every tile at once
            if not dest.is_file():
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(".part.jpg")
                self.thumbnailer(path, at, tmp)
                tmp.replace(dest)
        return dest

    def clip_dir(self) -> Path:
        return self.output_dir or self.config().clip.output_dir

    def clip_keys(self, clip: Path) -> list[tuple[float, str, bool]]:
        """The keys held during a clip (its sidecar's) for an overlay over it; [] if it has
        none, or has them in its video already."""
        try:
            sidecar = ClipSidecar.model_validate_json(clip.with_suffix(".json").read_bytes())
        except (ValidationError, OSError):
            return []
        return [] if sidecar.keys_burned else list(sidecar.inputs or [])

    def keys_position(self) -> str:
        try:
            return self.config().clip.keys_position
        except Exception:
            return "middle-left"

    def share_caption(self) -> str:
        """What goes on the clipboard next to a shared clip ("": nothing)."""
        try:
            return self.config().clip.share_caption
        except Exception:  # a broken config must not stop a copy
            return ""

    def clips(self, path: Path) -> list[dict[str, Any]]:
        """Clips cut from this recording (by its sidecars' `source`), in recording order."""
        out = self.clip_dir()
        found = []
        for sidecar_path, sidecar in clips_from(out, path):
            clip = sidecar_path.with_name(sidecar.clip)
            found.append(
                {
                    "file": clip.relative_to(out).as_posix(),
                    "name": clip.name,
                    "title": sidecar.title,
                    "score": sidecar.score,
                    "counts": {kind.value: n for kind, n in sidecar.counts.items()},
                    "start_s": sidecar.source_start_s,
                    "end_s": sidecar.source_end_s,
                    "created_at": sidecar.created_at.isoformat(timespec="seconds"),
                    "size": clip.stat().st_size,
                }
            )
        return sorted(found, key=lambda c: (c["start_s"], c["file"]))

    def clip_file(self, path: Path, file: str) -> Path:
        """A clip of this recording, named as `clips` lists it; KeyError for anything else."""
        for clip in self.clips(path):
            if clip["file"] == file:
                return self.clip_dir() / file
        raise KeyError(file)

    def all_clips(self) -> dict[str, Any]:
        """Every clip in the clip folder, best first, with the recording it came from (its
        library key when the recording is still in a recordings folder)."""
        out = self.clip_dir()
        keys = {same_path(p): f"{folder}/{p.name}" for folder, p in self.recordings()}
        clips: list[dict[str, Any]] = []
        total = 0
        for sidecar_path, sidecar in read_sidecars(out):
            clip = sidecar_path.with_name(sidecar.clip)
            if not clip.is_file():
                continue
            size = clip.stat().st_size
            total += size
            source = Path(sidecar.source)
            clips.append(
                {
                    "file": clip.relative_to(out).as_posix(),
                    "name": clip.name,
                    "title": sidecar.title,
                    "score": sidecar.score,
                    "counts": {kind.value: n for kind, n in sidecar.counts.items()},
                    "recorded_at": sidecar.recorded_at.isoformat(timespec="seconds"),
                    "created_at": sidecar.created_at.isoformat(timespec="seconds"),
                    "duration_s": round(sidecar.source_end_s - sidecar.source_start_s, 2),
                    "size": size,
                    "source": source.name,
                    "source_key": keys.get(same_path(source)),
                    "source_start_s": sidecar.source_start_s,
                    # The key overlay can go over it (not if it is in the video already).
                    "keys": bool(sidecar.inputs) and not sidecar.keys_burned,
                    "events": [
                        {"kind": e.kind.value, "t": round(e.t_s, 2)} for e in sidecar.events
                    ],
                }
            )
        clips.sort(key=lambda c: (-c["score"], c["recorded_at"]))
        return {"dir": str(out), "clips": clips, "total_size": total}

    def clip_in_folder(self, file: str) -> Path:
        """A clip in the clip folder by its relative path, if a sidecar describes it;
        KeyError for anything else (outside the folder, not a clip)."""
        clip = inside(self.clip_dir(), file)
        if clip is None or clip.suffix.lower() not in VIDEO_SUFFIXES:
            raise KeyError(file)
        sidecar_path = clip.with_suffix(".json")
        if not clip.is_file() or not sidecar_path.is_file():
            raise KeyError(file)
        try:
            sidecar = ClipSidecar.model_validate_json(sidecar_path.read_bytes())
        except (ValidationError, OSError):
            raise KeyError(file) from None
        if sidecar.clip != clip.name:
            raise KeyError(file)
        return clip

    def delete_clip(self, file: str) -> None:
        """Delete a clip and its sidecar (what `prune` does to low-scoring ones).

        ValueError while the clips are being re-encoded (`encode.py`).
        """
        clip = self.clip_in_folder(file)
        with self._clips_still():
            remove(clip)
            clip.with_suffix(".json").unlink(missing_ok=True)

    def rename_clip(self, file: str, text: str) -> dict[str, Any]:
        """Give a clip a name of one's own: the file and its sidecar are renamed, and the
        sidecar keeps the name as the clip's title. ValueError for a bad or taken name."""
        clip = self.clip_in_folder(file)
        stem = clean_stem(text, clip.suffix)
        target = clip.with_name(stem + clip.suffix)
        sidecar_path, new_sidecar = clip.with_suffix(".json"), target.with_suffix(".json")
        if not free_name(target, clip) or not free_name(new_sidecar, sidecar_path):
            raise ValueError(f"клип {target.name} уже есть")
        with self._clips_still():
            sidecar = ClipSidecar.model_validate_json(sidecar_path.read_bytes())
            if target != clip:
                move(clip, target)
            renamed = sidecar.model_copy(update={"clip": target.name, "title": stem})
            try:
                renamed.save(new_sidecar)
            except OSError:
                move(target, clip)  # the clip without its sidecar would drop out of the list
                raise
            if new_sidecar.name != sidecar_path.name:
                sidecar_path.unlink(missing_ok=True)
        out = self.clip_dir()
        return {"file": target.relative_to(out).as_posix(), "name": target.name, "title": stem}

    @contextlib.contextmanager
    def _clips_still(self) -> Iterator[None]:
        """Hold the clip folder against a re-encoding pass, which rewrites clips by name."""
        with folder_lock(self.clip_dir()) as mine:
            if not mine:
                raise ValueError("сейчас клипы сжимаются: попробуйте, когда сжатие закончится")
            yield

    def clip_counts(self) -> dict[str, int]:
        """Clips per recording, keyed like `clips_from` compares paths; one pass over the folder."""
        counts: dict[str, int] = {}
        try:
            out = self.clip_dir()
        except Exception:  # a broken config: no clip folder to look in
            return counts
        for path, sidecar in read_sidecars(out):
            if path.with_name(sidecar.clip).is_file():
                key = same_path(Path(sidecar.source))
                counts[key] = counts.get(key, 0) + 1
        return counts

    def delete_recording(self, path: Path) -> dict[str, Any]:
        """Delete a recording by hand. Its review is kept if it has answers (labelled data).

        ValueError while it is being written or a job works on it.
        """
        if self.clock() - path.stat().st_mtime < WRITING_S:
            raise ValueError("запись ещё идёт")
        job = self.job(path)
        if job is not None and job["state"] in ("queued", "running"):
            raise ValueError("над записью сейчас идёт работа: дождитесь её конца")
        kinds = list(self.config().detection)
        _, reviewed = review_state(path, kinds)
        delete_recording(path, kinds, keep_reviews=reviewed)
        with self._lock:
            self._probes.pop(path, None)
        return {"deleted": path.name, "review_kept": reviewed}

    def rename_recording(self, path: Path, text: str) -> Path:
        """Rename a recording, with its scans and labels, and point its clips at the new name.

        ValueError for a bad or taken name, while it is written, or while a job works on it.
        """
        if self.clock() - path.stat().st_mtime < WRITING_S:
            raise ValueError("запись ещё идёт")
        job = self.job(path)
        if job is not None and job["state"] in ("queued", "running"):
            raise ValueError("над записью сейчас идёт работа: дождитесь её конца")
        target = path.with_name(clean_stem(text, path.suffix) + path.suffix)
        if target == path:
            return path
        moves = [(path, target)] + [
            (review_dir_for(path, kind), review_dir_for(target, kind))
            for kind in EventType
            if review_dir_for(path, kind).is_dir()
        ]
        for src, dest in moves:
            if not free_name(dest, src):
                raise ValueError(f"{dest.name} уже есть")
        old_key = same_path(path)
        done: list[tuple[Path, Path]] = []
        try:
            for src, dest in moves:
                move(src, dest)
                done.append((src, dest))
        except OSError:
            for src, dest in reversed(done):  # all or nothing
                with contextlib.suppress(OSError):
                    move(dest, src)
            raise
        for _, dest in moves[1:]:  # a rescan carries answers over by the video's path
            file = dest / SESSION_FILE
            with contextlib.suppress(OSError, ValueError):
                session = ReviewSession.load(file)
                video = session.video.model_copy(update={"path": str(target)})
                session.model_copy(update={"video": video}).save(file)
        with contextlib.suppress(Exception):  # a broken config: no clip folder to update
            for sidecar_path, sidecar in read_sidecars(self.clip_dir()):
                if same_path(Path(sidecar.source)) == old_key:
                    sidecar.model_copy(update={"source": str(target)}).save(sidecar_path)
        with self._lock:
            self._probes.pop(path, None)
            self._jobs.pop(path, None)
        if self.on_change is not None:
            self.on_change(path)
        return target

    def disk(self) -> dict[str, Any]:
        """Space the recordings take, and what is left on their drives."""
        total = 0
        free: dict[str, int] = {}
        for folder in self.dirs:
            if not folder.is_dir():
                continue
            total += sum(
                p.stat().st_size
                for p in folder.iterdir()
                if p.suffix.lower() in VIDEO_SUFFIXES and p.is_file()
            )
            drive = folder.anchor or str(folder)
            free[drive] = shutil.disk_usage(folder).free
        st = self.config().storage
        return {
            "recordings_size": total,
            "free": free,
            "keep_days": st.keep_days,
            "max_gb": st.max_gb,
        }

    def listing(self) -> list[dict[str, Any]]:
        clips = self.clip_counts()
        entries = []
        for folder, path in self.recordings():
            entry = self.entry(folder, path)
            entry["clips"] = clips.get(same_path(path), 0)
            entries.append(entry)
        return entries

    # --- jobs -------------------------------------------------------------------------

    def job(self, path: Path) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(path)
            return job.payload() if job else None

    def start(self, path: Path, action: str) -> dict[str, Any]:
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action!r}")
        if self.clock() - path.stat().st_mtime < WRITING_S:
            raise ValueError("the recording is still being written")
        if action == "clips":
            load_reviewed(path, self.config())  # refuse now, not in the background
        with self._lock:
            current = self._jobs.get(path)
            if current is not None and current.state in ("queued", "running"):
                return current.payload()
            job = Job(action)
            self._jobs[path] = job
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._work, name="library-jobs", daemon=True)
                self._worker.start()
        self._queue.put((path, job))
        return job.payload()

    def wait(self, timeout: float = 60.0) -> None:
        """Block until every queued job has finished (for tests and the CLI)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if all(j.state in ("done", "error") for j in self._jobs.values()):
                    return
            time.sleep(0.05)
        raise TimeoutError("library jobs did not finish")

    def _work(self) -> None:
        while True:
            path, job = self._queue.get()
            self._run(path, job)

    def _run(self, path: Path, job: Job) -> None:
        def report(stage: str, done: float, total: float) -> None:
            with self._lock:
                job.stage, job.done, job.total = stage, done, total

        with self._lock:
            job.state = "running"
        try:
            if job.action == "scan":
                self.scanner(path, self.config(), progress=report)
            elif job.action == "clips":
                results = self.cutter(
                    path, self.config(), output_dir=self.clip_dir(), progress=report
                )
                cut = [r for r in results if not r.skipped]
                summary = {
                    "planned": len(results),
                    "cut": len(cut),
                    "kept": len(results) - len(cut),
                    "replaced": sum(1 for r in cut if r.replaced is not None),
                }
                with self._lock:
                    job.result = summary
            else:
                report("measure", 0, 1)
                length = self.prober(path).duration_s  # a cut-off file: read from its end
                self.repairer(path, progress=report, duration_s=length)
        except Exception as exc:  # shown on the page; a failed job must not kill the worker
            with self._lock:
                job.state, job.error = "error", f"{type(exc).__name__}: {exc}"
        else:
            with self._lock:
                job.state = "done"
        finally:
            with self._lock:
                job.finished_at = self.clock()
            if self.on_change is not None:
                self.on_change(path)
