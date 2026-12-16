"""Live mode: clips saved from OBS's replay buffer while the match goes on.

No recording of the whole match. While a match is on, OBS keeps its replay buffer (the last
90 s, `RecRBTime` in the OBS profile) and the live detector watches the screen. Each own
event is handed here. Events join a clip as when cutting a recording (each less than
`merge_gap_s` after the previous one), but only within `live_chain_s` of its first event,
so the clip still fits the buffer. Once nothing can join any more (`merge_gap_s` after the
last event, or the extension is over and its post roll filmed), the buffer is
saved, and the clip window is cut out of the saved file without re-encoding, with the same
naming, score and sidecar JSON as clips cut from recordings. The saved buffer is deleted.

The player can save a moment too, with OBS's own "save replay" hotkey (`[obs] save_hotkey`,
bound by the OBS set-up): no key is read here. Every second the clipper asks OBS for the
file it saved last; one it did not save itself is the player's, and its last `hotkey_s` are
cut into a clip of a `manual` event. When the match ends, a notification sums up its clips.

Times: an event carries the wall time of its popup's first frame. The saved file ends when
the save was asked for, so it starts `duration` before that; event times inside it follow.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from finals_clipper import notify
from finals_clipper.clips import ClipPolicy, ClipScheduler, move_clip
from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.media import MediaError, cut_copy, probe
from finals_clipper.planner import PlannedClip, Window, plan_clips, score_events
from finals_clipper.process import cut_clip, plan

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from finals_clipper.clips import ClipRequest
    from finals_clipper.config import AppConfig
    from finals_clipper.input_log import InputRecorder
    from finals_clipper.media import VideoInfo
    from finals_clipper.process import ClipSidecar

log = logging.getLogger(__name__)

TICK_S = 0.25
# A match this long without one own event most likely means the detector does not see the
# game's popups (another HUD scale, resolution or language): the player is told.
QUIET_MATCH_S = 300.0
HOTKEY_POLL_S = 1.0  # how often OBS is asked whether the player saved the buffer


class ReplaySaver(Protocol):
    def save_replay(self) -> Path:
        """Save the replay buffer; returns the file once it is written. ObsError if not."""
        ...

    def last_replay(self) -> Path | None:
        """The file OBS saved the buffer to last, by whoever. ObsError if OBS is gone."""
        ...


KIND_FORMS = {
    EventType.ELIMINATION: ("килл", "килла", "киллов"),
    EventType.ASSIST: ("ассист", "ассиста", "ассистов"),
    EventType.REVIVE: ("ревайв", "ревайва", "ревайвов"),
}


def match_summary(clips: int, kinds: Counter[EventType]) -> str:
    """ "5 клипов: 3 килла, 1 ассист, 2 ревайва" for the end-of-match notification."""
    head = f"{clips} {notify.plural(clips, 'клип', 'клипа', 'клипов')}"
    parts = [
        f"{n} {notify.plural(n, *KIND_FORMS[kind])}"
        for kind, n in sorted(kinds.items(), key=lambda kv: list(EventType).index(kv[0]))
        if kind in KIND_FORMS and n
    ]
    if kinds[EventType.MANUAL]:
        parts.append(f"кнопкой {kinds[EventType.MANUAL]}")
    return head + (": " + ", ".join(parts) if parts else "")


@dataclass(slots=True)
class SavedClip:
    at: str  # wall time, HH:MM:SS
    events: int
    clips: list[str] = field(default_factory=list)
    error: str | None = None


def post_roll(config: AppConfig) -> float:
    """The longest video kept after an event, over every kind."""
    clip = config.clip
    return max([clip.post_roll_s, *(w.post_roll_s for w in clip.window.values())])


class LiveClipper:
    """Own events in, clips out, while `arm`ed (a match is on and the buffer runs)."""

    def __init__(
        self,
        config: AppConfig,
        saver: ReplaySaver,
        *,
        output_dir: Path | None = None,
        dry_run: bool = False,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = datetime.now,
        prober: Callable[[Path], VideoInfo] = probe,
        cutter: Callable[[Path, Path, float, float], float] = cut_copy,
        background: bool = True,
        inputs: InputRecorder | None = None,
    ) -> None:
        self.config = config
        self._inputs = inputs  # the keys held, for the overlay ([clip] keys)
        self._saver = saver
        self._out = output_dir or config.clip.output_dir
        self.dry_run = dry_run
        self._clock, self._now = clock, now
        self._prober, self._cutter = prober, cutter
        self._policy = ClipPolicy(
            post_roll(config), config.clip.live_chain_s, config.clip.merge_gap_s
        )
        self._scheduler = ClipScheduler(self._policy)
        self._lock = threading.Lock()  # the scheduler and the history
        self._saving = threading.Lock()  # one save at a time, in order
        self._armed = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._background = background  # tick on a thread of its own (tests tick by hand)
        self.history: list[SavedClip] = []  # newest last
        self._seen: Path | None = None  # the last saved buffer known not to be the player's
        self._last_poll = -1e9
        self._clips = 0  # this match's clips, for the notification at its end
        self._kinds: Counter[EventType] = Counter()
        self._events = 0  # own events this match
        self._armed_at = 0.0
        self._unclaimed = False  # a save of ours timed out: OBS may write it later
        self.quiet_matches = 0  # long matches in a row without one event

    # --- the match ------------------------------------------------------------------------

    def arm(self) -> None:
        """A match began and the buffer runs: take events and save clips."""
        with self._lock:
            if self._armed:
                return
            self._armed = True
            self._scheduler = ClipScheduler(self._policy)
            self._clips, self._kinds = 0, Counter()
            self._events, self._armed_at = 0, self._clock()
        try:  # what OBS saved before this match is not a hotkey save of this one
            self._seen = self._saver.last_replay()
        except Exception as exc:
            log.debug("last replay unknown: %s", exc)
            self._seen = None
        self._last_poll = self._clock()
        if self._inputs is not None:
            self._inputs.start()
        self._stop.clear()
        if self._background:
            self._thread = threading.Thread(target=self._run, name="live-clipper", daemon=True)
            self._thread.start()

    def disarm(self, *, flush: bool = True) -> None:
        """The match ended: save what still waits (while the buffer still runs), then stop.

        `flush=False` drops it instead (the buffer is gone, OBS stopped).
        """
        with self._lock:
            if not self._armed:
                return
            self._armed = False
            waiting = self._scheduler.pop_all()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)
            self._thread = None
        if flush:
            for request in waiting:
                self._save(request)
            self.check_hotkey()  # a save just before the match ended
        elif waiting:
            log.warning("buffer gone: %d clips not saved", len(waiting))
        if self._inputs is not None:
            self._inputs.stop()
        with self._lock:
            clips, kinds, events = self._clips, self._kinds, self._events
            self._clips, self._kinds = 0, Counter()
            length = self._clock() - self._armed_at
        if not flush:
            return
        if events or clips:
            self.quiet_matches = 0
        elif length >= QUIET_MATCH_S:
            self.quiet_matches += 1
            log.warning(
                "a %.0f min match without one own event (%d in a row): does the detector see "
                "the game's popups?",
                length / 60,
                self.quiet_matches,
            )
        if not self.config.session.notify:
            return
        if clips:
            notify.notify("Матч закончился", match_summary(clips, kinds))
        elif events == 0 and length >= QUIET_MATCH_S:
            notify.notify(
                "Матч закончился: событий не найдено",
                "Ни килла, ни ассиста, ни ревайва. Если они были, откройте «Обзор»: "
                "детектор мог не узнать интерфейс игры.",
            )

    @property
    def armed(self) -> bool:
        return self._armed

    def on_event(self, event: GameEvent) -> None:
        """An own event from the detector (any thread). Ignored while not armed."""
        lag = (self._now() - event.at.wall).total_seconds()
        stamped = GameEvent(
            kind=event.kind,
            at=Timestamp(mono=self._clock() - max(0.0, lag), wall=event.at.wall),
            confidence=event.confidence,
        )
        with self._lock:
            if not self._armed:
                return
            self._events += 1
            last = self._scheduler.last_mono()
            if last is not None and stamped.at.mono < last:
                # Out of order by a hair (kinds fire after different streaks, clock jitter):
                # it still belongs to the last clip, at the same moment as the one before.
                stamped = GameEvent(
                    stamped.kind, Timestamp(last, stamped.at.wall), stamped.confidence
                )
            self._scheduler.add(stamped)

    # --- saving ---------------------------------------------------------------------------

    def tick(self) -> None:
        with self._lock:
            due = self._scheduler.pop_due(self._clock()) if self._armed else []
        for request in due:
            self._save(request)
        if self._armed and self._clock() - self._last_poll >= HOTKEY_POLL_S:
            self._last_poll = self._clock()
            self.check_hotkey()

    def check_hotkey(self) -> None:
        """Cut a clip from a buffer the player saved with OBS's hotkey, if there is a new one."""
        with self._saving:
            self._hotkey_locked()

    def _hotkey_locked(self) -> None:
        try:
            last = self._saver.last_replay()
        except Exception as exc:  # OBS busy or gone: the session loop sees to that
            log.debug("could not ask OBS for its last replay: %s", exc)
            return
        if last is None or last == self._seen:
            return
        self._seen = last
        if self._unclaimed:  # the save of ours that timed out, written after all: not a press
            self._unclaimed = False
            log.warning("a late save of ours (%s) is left in OBS's folder", last.name)
            return
        entry = SavedClip(self._now().strftime("%H:%M:%S"), 1)
        try:
            if self.dry_run or not last.is_file():
                log.info("hotkey save %s: dry run or gone, no clip", last.name)
                return
            entry.clips = self._cut_hotkey(last)
        except Exception as exc:
            log.exception("could not cut the clip saved with the hotkey")
            entry.error = str(exc)
        with self._lock:
            self.history = [*self.history[-49:], entry]
        if entry.clips and self.config.session.notify:
            key = self.config.obs.save_key or "клавише"
            notify.notify("Клип сохранён", f"по {key}: последние {self.config.clip.hotkey_s:.0f} с")

    def _cut_hotkey(self, replay: Path) -> list[str]:
        """The last `hotkey_s` of a buffer the player saved, as a clip of a `manual` event."""
        saved = self._saved_at(replay)
        info = self._prober(replay)
        starts = saved - timedelta(seconds=info.duration_s)
        press = GameEvent(
            EventType.MANUAL, Timestamp(mono=info.duration_s, wall=saved), confidence=1.0
        )
        [clip] = plan_clips(
            [press],
            max_extension_s=0.0,
            default_window=Window(self.config.clip.hotkey_s, 0.0),
            bounds=(0.0, info.duration_s),
        )
        return self._cut_planned(replay, [clip], starts)

    def _run(self) -> None:
        while not self._stop.wait(TICK_S):
            try:
                self.tick()
            except Exception:  # the loop must outlive one bad save
                log.exception("live clip failed")

    def _save(self, request: ClipRequest) -> None:
        with self._saving:
            entry = SavedClip(self._now().strftime("%H:%M:%S"), len(request.events))
            try:
                if self.dry_run:
                    log.info("dry run: would save a clip of %s", _describe(request.events))
                else:
                    entry.clips = self._cut(request)
            except Exception as exc:  # reported on the page; the next clip may work
                log.exception("could not save a live clip")
                entry.error = str(exc)
            with self._lock:
                self.history = [*self.history[-49:], entry]

    def _cut(self, request: ClipRequest) -> list[str]:
        # A save of the player's not seen yet would pass for ours' "before" and be lost.
        self._hotkey_locked()
        asked, asked_mono = self._now(), self._clock()
        try:
            replay = self._saver.save_replay()
        except Exception:
            self._unclaimed = True  # OBS may still write it: not to be taken for a press
            raise
        self._seen = replay  # ours, not the player's (even if it cannot be read below)
        info = self._prober(replay)
        starts = asked - timedelta(seconds=info.duration_s)
        # Where each event sits in the file, on the monotonic clock: the wall clock may jump
        # (summer time, a time sync) and would move every event out of the buffer.
        events = [
            GameEvent(
                kind=e.kind,
                at=Timestamp(mono=info.duration_s - (asked_mono - e.at.mono), wall=e.at.wall),
                confidence=e.confidence,
            )
            for e in request.events
        ]
        if events[0].at.mono < 0:
            log.warning(
                "the buffer is shorter than the clip: it starts %.1f s late", -events[0].at.mono
            )
        return self._cut_planned(replay, plan(events, self.config, info.duration_s), starts)

    def _saved_at(self, replay: Path) -> datetime:
        """When the player pressed the save key: OBS creates the file then, and reports it
        only once written (seconds later). Now, if the file's time is not believable."""
        now = self._now()
        try:
            st = replay.stat()
            created = datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_ctime))
        except OSError:
            return now
        return created if timedelta(0) <= now - created <= timedelta(seconds=30) else now

    def _cut_planned(self, replay: Path, clips: list[PlannedClip], starts: datetime) -> list[str]:
        """Cut `clips` out of a saved buffer, then delete it (kept whole if cutting fails)."""
        made: list[str] = []
        try:
            if not clips:  # nothing fits the buffer (it is shorter than thought): keep it
                raise MediaError("no clip fits the saved buffer")
            for clip in clips:
                score = score_events(clip.events, self.config.scoring)
                final, sidecar = cut_clip(
                    replay, clip, score, self.config, self._out, starts, self._now(),
                    cutter=self._cutter,
                )  # fmt: skip
                self._attach_inputs(final, sidecar)
                made.append(final.name)
                with self._lock:
                    self._clips += 1
                    self._kinds.update(e.kind for e in clip.events)
                log.info("live clip %s (%s)", final, _describe(clip.events))
        except (MediaError, OSError):
            if made:
                raise
            # Cutting failed: keep the whole saved buffer as the clip rather than nothing.
            dest = self._out / starts.strftime("%Y-%m-%d") / replay.name
            final = move_clip(replay, dest)
            log.warning("could not cut the replay; kept it whole as %s", final)
            with self._lock:
                self._clips += 1
            return [final.name]
        replay.unlink(missing_ok=True)
        return made

    def _attach_inputs(self, clip: Path, sidecar: ClipSidecar) -> None:
        """The keys held during the clip go into its sidecar, for the overlay."""
        if self._inputs is None:
            return
        try:
            length = sidecar.source_end_s - sidecar.source_start_s
            changes = self._inputs.between(
                sidecar.recorded_at, sidecar.recorded_at + timedelta(seconds=length)
            )
            sidecar.inputs = changes
            sidecar.save(clip.with_suffix(".json"))
        except Exception:  # the clip matters more than its overlay
            log.exception("could not keep the keys of %s", clip.name)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "armed": self._armed,
                "dry_run": self.dry_run,
                "waiting": self._scheduler.pending_count if self._armed else 0,
                "saved": [
                    {"at": s.at, "events": s.events, "clips": s.clips, "error": s.error}
                    for s in self.history[-10:]
                ],
                "clips": sum(len(s.clips) for s in self.history),
                "quiet_matches": self.quiet_matches,
            }


def _describe(events: tuple[GameEvent, ...] | list[GameEvent]) -> str:
    return ", ".join(f"{e.kind.value} {e.at.wall:%H:%M:%S}" for e in events)
