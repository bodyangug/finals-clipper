"""The live detector behind the status page: frames in, scores, events and previews out.

A `FrameSource` yields BGR frames with their time: the screen (`ScreenSource`), or a
recording played at real speed (`VideoFileSource`), which shows the whole live pipeline
working without the game.

The detectors read only a band of the image: the popups' region and the death bar. While
nobody looks at the preview, the detector asks the source for just that band (`crop_to`),
which spares copying and converting two thirds of every frame; the page's preview brings
the whole frame back for as long as it is watched.
"""

from __future__ import annotations

import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

import cv2
import numpy as np

from finals_clipper.detectors.player_state import DeathBar
from finals_clipper.detectors.score_row import SAMPLES_S, ScoreRow
from finals_clipper.detectors.template import TemplateDetector, TemplateError, detector_for
from finals_clipper.engine import EventEngine, EventRule
from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.media import NO_WINDOW, MediaError, PixelRegion, find_tool, probe

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from numpy.typing import NDArray

    from finals_clipper.capture import Box, Placement
    from finals_clipper.config import AppConfig

    BgrFrame = NDArray[np.uint8]

PREVIEW_WIDTH = 960
# An event seen while dead waits this long after its popup for the yellow score row that
# says it is the player's own (an assist credited after death); then it is a teammate's.
ROW_WAIT_S = SAMPLES_S[-1] + 0.2
WATCHED_S = 3.0  # the preview counts as watched this long after the page last fetched it
BAND_MARGIN = 4  # pixels around the regions the band must hold, for rounding


class FrameSource(Protocol):
    @property
    def description(self) -> str: ...

    def frames(self) -> Iterator[tuple[float, BgrFrame, Placement | None]]:
        """Yield `(seconds, BGR frame, placement)`; closing the iterator releases the source.

        Placement None: the frame is the whole image; otherwise the part of it `crop_to` asked for.
        """
        ...

    def crop_to(self, box: Box | None) -> None:
        """Deliver only `box` (fractions of the image) from now on, or all of it; may ignore it."""
        ...


class VideoFileSource:
    """A recording decoded by ffmpeg at real speed (or as fast as possible)."""

    def __init__(
        self,
        path: Path,
        *,
        fps: float = 10.0,
        start_s: float = 0.0,
        realtime: bool = True,
        hwaccel: str | None = None,
    ) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive")
        self.path, self.fps, self.start_s = path, fps, max(0.0, start_s)
        self.realtime, self.hwaccel = realtime, hwaccel

    @property
    def description(self) -> str:
        return f"запись {self.path.name}" + (f" с {_clock(self.start_s)}" if self.start_s else "")

    def crop_to(self, box: Box | None) -> None:
        """Ignored: ffmpeg decodes whole frames anyway."""

    def frames(self) -> Generator[tuple[float, BgrFrame, Placement | None]]:
        info = probe(self.path)
        args = [find_tool("ffmpeg"), "-v", "error", "-nostdin"]
        if self.hwaccel:
            args += ["-hwaccel", self.hwaccel]
        if self.start_s:
            args += ["-ss", f"{self.start_s:.3f}"]
        if self.realtime:
            args += ["-readrate", "1"]
        args += [
            "-i", str(self.path), "-an", "-sn", "-dn",
            "-vf", f"fps={self.fps}", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
        ]  # fmt: skip
        size = info.width * info.height * 3
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=err, creationflags=NO_WINDOW
            )
            assert proc.stdout is not None
            finished = False
            try:
                index = 0
                while len(chunk := proc.stdout.read(size)) == size:
                    frame = np.frombuffer(chunk, dtype=np.uint8).reshape(info.height, info.width, 3)
                    yield self.start_s + index / self.fps, frame, None
                    index += 1
                finished = True
            finally:
                if not finished:  # closed early: stop ffmpeg, its exit code means nothing
                    proc.kill()
                proc.stdout.close()
                code = proc.wait()
            if code != 0:
                err.seek(0)
                lines = err.read().decode("utf-8", "replace").strip().splitlines()
                raise MediaError(lines[-1] if lines else f"ffmpeg exit code {code}")


@dataclass(slots=True)
class _Track:
    kind: EventType
    threshold: float
    detector: TemplateDetector | None
    error: str | None = None
    region: PixelRegion | None = None
    score: float = 0.0
    history: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=900))
    crop_jpeg: bytes | None = None


@dataclass(slots=True)
class _Held:
    """An event waiting for its verdict: own, or a spectated teammate's."""

    event: GameEvent
    dead: bool  # the death bar was up on its first frame
    until: float  # source time by which the score row must have shown
    own: bool = False


@dataclass(frozen=True, slots=True)
class LiveEvent:
    kind: EventType
    t_s: float
    wall: datetime
    confidence: float
    counted: bool = True  # False: the popup appeared while the player was dead (a teammate's)


class LiveDetector:
    """Runs the detector over a frame source on a background thread; the page polls it."""

    def __init__(
        self,
        config: AppConfig,
        source: FrameSource,
        *,
        history_s: float = 60.0,
        preview_every_s: float = 0.4,
        clock: Callable[[], float] = time.monotonic,
        score_row: ScoreRow | None = None,
        wall: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._config = config
        self._source = source
        self._history_s = history_s
        self._preview_every = preview_every_s
        self._clock, self._wall = clock, wall
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._engine = EventEngine(
            {k: EventRule.from_config(r) for k, r in config.detection.items()},
            max_frame_gap_s=1.0,
        )
        self._tracks: dict[EventType, _Track] = {}
        for kind, rule in config.detection.items():
            try:
                detector: TemplateDetector | None = TemplateDetector.from_files(
                    rule.templates, rule.scales
                )
                error = None
            except (TemplateError, OSError) as exc:
                detector, error = None, str(exc)
            self._tracks[kind] = _Track(kind, rule.threshold, detector, error)
        self._events: deque[LiveEvent] = deque(maxlen=50)
        gate = config.player_state.gate_while_dead
        self._bar = DeathBar.from_config(config.player_state) if gate else None
        self._row = score_row  # loaded on the first event seen while dead, if not given
        self._row_error: str | None = None
        self._held: deque[_Held] = deque()
        # Called with each of the player's own events, in order, once decided (the clipper).
        self._listeners: list[Callable[[GameEvent], None]] = []
        self._dead = False
        self._dead_log: deque[tuple[float, bool]] = deque(maxlen=120)  # (t, dead), last seconds
        self._frame_size: tuple[int, int] | None = None
        self._band: Box | None = None  # what the detectors need, once the size is known
        self._asked: Box | None = None  # what the source was last asked for
        self._watched_until = -1e9
        self._cropped = False
        self._frames = 0
        self._times: deque[float] = deque(maxlen=30)
        self._last_t = 0.0
        self._last_preview = -1e9
        self._preview: bytes | None = None
        self._running = False
        self._finished = False
        self._error: str | None = None

    # --- thread ----------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="live-detector", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        self._stop.set()
        self.join(timeout_s)

    def join(self, timeout_s: float | None = None) -> None:
        """Wait for the source to run out (or for `stop`)."""
        if self._thread is not None:
            self._thread.join(timeout_s)

    def _run(self) -> None:
        frames = self._source.frames()
        try:
            for t, frame, placement in frames:
                if self._stop.is_set():
                    break
                self.process(t, frame, placement)
                self._ask_source()
            else:
                with self._lock:
                    self._finished = True
        except Exception as exc:  # capture APIs raise many kinds; the page shows any of them
            with self._lock:
                self._error = f"{type(exc).__name__}: {exc}"
        finally:
            close = getattr(frames, "close", None)
            if close is not None:
                close()
            with self._lock:
                self._running = False

    # --- per frame -------------------------------------------------------------------------

    def add_listener(self, listener: Callable[[GameEvent], None]) -> None:
        """`listener(event)` gets every own event once decided, on the detector's thread."""
        self._listeners.append(listener)

    def process(
        self, t: float, frame: BgrFrame, placement: Placement | None = None
    ) -> list[LiveEvent]:
        """One frame; returns the events decided on it (own or not), oldest first.

        `placement`: where the frame sits in the image, when it is only a part of it.
        """
        view = _View.of(frame, placement)
        if self._frame_size != (view.width, view.height):
            self._layout(view.width, view.height)
        grays: dict[PixelRegion, NDArray[np.uint8]] = {}  # the tracks share their region
        scores: dict[EventType, float | None] = {}
        for kind, track in self._tracks.items():
            r = track.region
            crop = view.crop(r) if r is not None else None
            if track.detector is None or r is None or crop is None or track.error:
                scores[kind] = None
                continue
            if r not in grays:
                grays[r] = np.asarray(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
            scores[kind] = track.detector.score(grays[r])
        dead = False
        if self._bar is not None:
            strip = view.crop(self._bar.region(view.width, view.height))
            dead = strip is not None and self._bar.strip_is_dead(strip, view.height)
        self._dead_log.append((t, dead))
        for e in self._engine.feed(Timestamp(mono=t, wall=self._wall()), scores):
            was_dead = self._dead_at(e.at.mono)
            waits = was_dead and self._row_for(e.kind) is not None
            self._held.append(_Held(e, was_dead, e.at.mono + ROW_WAIT_S if waits else e.at.mono))
        self._look_for_rows(t, view)
        events = self._release(t)

        now = self._clock()
        with self._lock:
            self._cropped = not view.whole
            self._frames += 1
            self._dead = dead
            self._times.append(now)
            self._last_t = t
            for kind, track in self._tracks.items():
                value = scores.get(kind)
                track.score = value if value is not None else 0.0
                track.history.append((t, track.score))
                while track.history and track.history[0][0] < t - self._history_s:
                    track.history.popleft()
            self._events.extend(events)
        for decided in events:
            if decided.counted:
                own = GameEvent(
                    kind=decided.kind,
                    at=Timestamp(decided.t_s, decided.wall),
                    confidence=decided.confidence,
                )
                for listener in self._listeners:
                    listener(own)
        if view.whole and now - self._last_preview >= self._preview_every:
            self._last_preview = now
            self._render(frame)
        return events

    def _ask_source(self) -> None:
        """Ask the source for the band only while nobody watches the preview."""
        with self._lock:
            watched = self._clock() < self._watched_until
        want = None if watched else self._band
        if want != self._asked:
            self._asked = want
            self._source.crop_to(want)

    def _row_for(self, kind: EventType) -> ScoreRow | None:
        """The score-row detector if it can tell this kind's own events; loaded once."""
        if self._row is None and self._row_error is None:
            try:
                self._row = ScoreRow.from_config(self._config)
            except (ValueError, OSError) as exc:
                self._row_error = str(exc)
        return self._row if self._row is not None and self._row.knows(kind) else None

    def _look_for_rows(self, t: float, view: _View) -> None:
        """Held events seen while dead: does this frame show their score row?"""
        for held in self._held:
            e = held.event
            if not held.dead or held.own or not (e.at.mono + SAMPLES_S[0] <= t <= held.until):
                continue
            row, r = self._row_for(e.kind), self._tracks[e.kind].region
            crop = view.crop(r) if r is not None else None
            if row is None or crop is None:
                continue
            if row.score(crop, e.kind, view.height) >= row.threshold:
                held.own = True

    def _release(self, t: float) -> list[LiveEvent]:
        """Events whose verdict is in, in the order they fired (a held one holds the rest)."""
        out: list[LiveEvent] = []
        while self._held and (self._held[0].own or t >= self._held[0].until):
            held = self._held.popleft()
            e = held.event
            counted = not held.dead or held.own
            out.append(LiveEvent(e.kind, e.at.mono, e.at.wall, e.confidence, counted=counted))
        return out

    def _layout(self, width: int, height: int) -> None:
        self._frame_size = (width, height)
        for kind, track in self._tracks.items():
            roi = self._config.capture.roi.get(kind)
            if roi is None:
                track.error = "в конфиге нет ROI"
                continue
            track.region = PixelRegion(*roi.to_pixels(width, height))
            rule = self._config.detection[kind]
            try:  # the HUD scales with the frame: fit the templates to this size
                track.detector = detector_for(
                    rule, height, self._config.capture.template_resolution
                )
                track.detector.check_fits(track.region.width, track.region.height)
                track.error = None
            except (TemplateError, OSError) as exc:
                track.detector, track.error = None, str(exc)
        needed = [t.region for t in self._tracks.values() if t.region is not None]
        if self._bar is not None:
            needed.append(self._bar.region(width, height))
        self._band = None
        if needed:
            m = BAND_MARGIN
            self._band = (
                max(0, min(r.left for r in needed) - m) / width,
                max(0, min(r.top for r in needed) - m) / height,
                min(width, max(r.right for r in needed) + m) / width,
                min(height, max(r.bottom for r in needed) + m) / height,
            )

    def _render(self, frame: BgrFrame) -> None:
        height, width = frame.shape[:2]
        scale = min(1.0, PREVIEW_WIDTH / width)
        size = (round(width * scale), round(height * scale))
        small = np.asarray(cv2.resize(frame, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)
        crops: dict[EventType, bytes] = {}
        for kind, track in self._tracks.items():
            r = track.region
            if r is None:
                continue
            hit = track.score >= track.threshold
            color = (80, 220, 80) if hit else (200, 200, 200)
            p1 = (round(r.left * scale), round(r.top * scale))
            p2 = (round(r.right * scale) - 1, round(r.bottom * scale) - 1)
            cv2.rectangle(small, p1, p2, color, 2 if hit else 1)
            label = f"{kind.value} {track.score:.2f}"
            cv2.putText(small, label, (p1[0] + 3, p1[1] - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                        color, 1, cv2.LINE_AA)  # fmt: skip
            crop = frame[r.top : r.bottom, r.left : r.right]
            crops[kind] = _jpeg(crop, 85)
        preview = _jpeg(small, 75)
        with self._lock:
            self._preview = preview
            for kind, data in crops.items():
                self._tracks[kind].crop_jpeg = data

    # --- what the page reads ---------------------------------------------------------------

    def preview_jpeg(self) -> bytes | None:
        """The latest preview; asking for it brings whole frames back for a while."""
        with self._lock:
            self._watched_until = self._clock() + WATCHED_S
            return self._preview

    def _dead_at(self, t: float) -> bool:
        """Was the player dead on the last frame at or before `t` (an event's first frame)?"""
        for frame_t, dead in reversed(self._dead_log):
            if frame_t <= t:
                return dead
        return False

    def crop_jpeg(self, kind: EventType) -> bytes | None:
        with self._lock:
            self._watched_until = self._clock() + WATCHED_S
            track = self._tracks.get(kind)
            return track.crop_jpeg if track else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            times = list(self._times)
            span = times[-1] - times[0] if times else 0.0
            fps = (len(times) - 1) / span if span > 0 else 0.0
            if times and self._clock() - times[-1] > 3.0:
                fps = 0.0
            return {
                "source": self._source.description,
                "running": self._running,
                "finished": self._finished,
                "error": self._error,
                "frame_size": list(self._frame_size) if self._frame_size else None,
                "cropped": self._cropped,
                "frames": self._frames,
                "fps": round(fps, 1),
                "t": round(self._last_t, 2),
                "dead": self._dead,
                "gate": self._bar is not None,
                "tracks": [
                    {
                        "kind": kind.value,
                        "threshold": track.threshold,
                        "score": round(track.score, 3),
                        "error": track.error,
                        "history": [[round(t, 2), round(s, 3)] for t, s in track.history],
                    }
                    for kind, track in self._tracks.items()
                ],
                "events": [
                    {
                        "kind": e.kind.value,
                        "t": round(e.t_s, 2),
                        "wall": e.wall.isoformat(timespec="seconds"),
                        "confidence": round(e.confidence, 3),
                        "counted": e.counted,
                    }
                    for e in reversed(self._events)
                ],
            }


@dataclass(frozen=True, slots=True)
class _View:
    """A frame and where it sits in a `width` x `height` image."""

    frame: BgrFrame
    width: int
    height: int
    left: int = 0
    top: int = 0

    @classmethod
    def of(cls, frame: BgrFrame, placement: Placement | None) -> _View:
        if placement is None:
            return cls(frame, frame.shape[1], frame.shape[0])
        p = placement
        return cls(frame, p.width, p.height, p.left, p.top)

    @property
    def whole(self) -> bool:
        return self.frame.shape[:2] == (self.height, self.width)

    def crop(self, r: PixelRegion) -> BgrFrame | None:
        """The region `r` of the image, or None when this frame does not hold all of it."""
        h, w = self.frame.shape[:2]
        x0, y0, x1, y1 = (
            r.left - self.left,
            r.top - self.top,
            r.right - self.left,
            r.bottom - self.top,
        )
        if x0 < 0 or y0 < 0 or x1 > w or y1 > h:
            return None
        return self.frame[y0:y1, x0:x1]


def _jpeg(image: NDArray[np.uint8], quality: int) -> bytes:
    ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError("could not encode a preview image")
    return bytes(data.tobytes())


def _clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"
