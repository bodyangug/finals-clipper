"""Score detector settings against reviewed recordings (`review.json` + `scores.npy`).

A review gives, for every candidate fragment, how many events really happened there: the
corrected count when the reviewer set one, the detected count when they confirmed it, and
zero when they rejected it. Missed marks outside any fragment add one event each.
Fragments marked as spectating are left out: those popups belong to a teammate, and telling
them apart is the player-state detector's job, not the threshold's.

The saved score track is replayed through the event engine under each setting, so this
tunes threshold, streak length and cooldown. It cannot tune the ROI or the templates: the
scores were computed with the ones the scan used.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from finals_clipper.engine import EventRule
from finals_clipper.review.scan import find_events
from finals_clipper.review.store import (
    SCORES_FILE,
    SESSION_FILE,
    Candidate,
    ReviewSession,
    Verdict,
    load_scores,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    import numpy as np
    from numpy.typing import NDArray

    from finals_clipper.config import AppConfig, Roi
    from finals_clipper.events import EventType

MISSED_RADIUS_S = 3.0  # a detection this close to a missed mark counts as finding it


@dataclass(frozen=True, slots=True)
class Group:
    """A stretch of video with a known number of events: a candidate or a missed mark."""

    label: str
    start_s: float
    end_s: float
    first_s: float  # where its detected events were (for assigning overlapping windows)
    last_s: float
    truth: int | None  # None: not reviewed, or spectating (not scored)
    spectating: bool = False

    def distance(self, t: float) -> float:
        return max(self.first_s - t, 0.0, t - self.last_s)


@dataclass(slots=True)
class Reviewed:
    """One review session, ready to replay."""

    name: str
    session: ReviewSession
    scores: NDArray[np.float32]
    groups: list[Group]

    @property
    def event(self) -> EventType:
        return self.session.settings.event

    @property
    def scored(self) -> list[Group]:
        return [g for g in self.groups if g.truth is not None]


def truth_of(candidate: Candidate) -> int | None:
    if candidate.verdict is None and candidate.kills is None:
        return None
    if candidate.verdict is Verdict.SPECTATING:
        return None
    if candidate.kills is not None:
        return candidate.kills
    return candidate.detected_count if candidate.verdict is Verdict.CONFIRMED else 0


def load_reviewed(review_dir: Path) -> Reviewed:
    session = ReviewSession.load(review_dir / SESSION_FILE)
    scores_path = review_dir / SCORES_FILE
    if not scores_path.exists():
        raise ValueError(f"{review_dir}: no {SCORES_FILE}, scan the recording again")
    groups: list[Group] = []
    for c in session.candidates:
        times = [e.t for e in c.events] or [c.start_s]
        groups.append(
            Group(
                label=f"#{c.id}",
                start_s=c.start_s,
                end_s=c.end_s,
                first_s=min(times),
                last_s=max(times),
                truth=truth_of(c),
                spectating=c.verdict is Verdict.SPECTATING,
            )
        )
    for mark in session.missed:
        if mark.kind is not session.settings.event:
            continue
        if any(g.start_s <= mark.t <= g.end_s for g in groups if g.truth is not None):
            continue  # inside a reviewed fragment: its corrected count already says it
        groups.append(
            Group(
                label=f"missed {_clock(mark.t)}",
                start_s=mark.t - MISSED_RADIUS_S,
                end_s=mark.t + MISSED_RADIUS_S,
                first_s=mark.t,
                last_s=mark.t,
                truth=1,
            )
        )
    name = Path(session.video.path).name
    return Reviewed(name, session, load_scores(scores_path), groups)


@dataclass(frozen=True, slots=True)
class Setting:
    threshold: float
    consecutive_frames: int
    cooldown_s: float

    @property
    def rule(self) -> EventRule:
        return EventRule(self.threshold, self.consecutive_frames, self.cooldown_s)

    def __str__(self) -> str:
        return f"threshold {self.threshold:.2f}, {self.consecutive_frames} frames, " + (
            f"cooldown {self.cooldown_s:g} s"
        )


@dataclass(slots=True)
class Outcome:
    """How one setting did over one or more reviews."""

    setting: Setting
    groups: int = 0
    truth: int = 0
    found: int = 0
    exact: int = 0
    over: int = 0
    under: int = 0
    unreviewed: int = 0  # detections in fragments nobody reviewed: unknown, not an error
    spectating: int = 0  # detections in fragments marked as spectating
    outside: int = 0  # detections outside every fragment: unknown, not an error
    mismatches: list[tuple[str, str, int, int]] = field(default_factory=list)

    @property
    def errors(self) -> int:
        return self.over + self.under

    def add(self, other: Outcome) -> None:
        for name in ("groups", "truth", "found", "exact", "over", "under"):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.unreviewed += other.unreviewed
        self.spectating += other.spectating
        self.outside += other.outside
        self.mismatches += other.mismatches


def replay(reviewed: Reviewed, setting: Setting) -> Outcome:
    fps = reviewed.session.settings.fps
    events = find_events(reviewed.scores, fps, setting.rule, reviewed.event, datetime(2000, 1, 1))
    found = dict.fromkeys(range(len(reviewed.groups)), 0)
    outcome = Outcome(setting)
    for event in events:
        t = event.at.mono
        holders = [i for i, g in enumerate(reviewed.groups) if g.start_s <= t <= g.end_s]
        if not holders:
            outcome.outside += 1
            continue
        best = min(holders, key=lambda i: reviewed.groups[i].distance(t))
        found[best] += 1
    for i, group in enumerate(reviewed.groups):
        n = found[i]
        if group.truth is None:
            if group.spectating:
                outcome.spectating += n
            else:
                outcome.unreviewed += n
            continue
        outcome.groups += 1
        outcome.truth += group.truth
        outcome.found += n
        if n == group.truth:
            outcome.exact += 1
        else:
            outcome.over += max(0, n - group.truth)
            outcome.under += max(0, group.truth - n)
            outcome.mismatches.append((reviewed.name, group.label, n, group.truth))
    return outcome


def evaluate(reviews: Sequence[Reviewed], setting: Setting) -> Outcome:
    total = Outcome(setting)
    for reviewed in reviews:
        total.add(replay(reviewed, setting))
    return total


def default_grid(
    reviews: Sequence[Reviewed], current: Setting | None
) -> tuple[list[float], list[int], list[float]]:
    """Thresholds from the highest candidate threshold up (below it nothing was reviewed)."""
    floor = max(r.session.settings.candidate_threshold for r in reviews)
    start = math.ceil(round(floor * 20, 6)) / 20
    thresholds = [round(start + 0.05 * i, 2) for i in range(int((0.95 - start) / 0.05) + 1)]
    frames = [1, 2, 3, 4]
    cooldowns = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    if current is not None:
        if current.threshold >= floor:
            thresholds = sorted({*thresholds, current.threshold})
        frames = sorted({*frames, current.consecutive_frames})
        cooldowns = sorted({*cooldowns, current.cooldown_s})
    return thresholds, frames, cooldowns


@dataclass(frozen=True, slots=True)
class Recommendation:
    best: Outcome
    threshold_range: tuple[float, float]  # thresholds that are as good at these frames/cooldown
    by_threshold: list[Outcome]  # every threshold at the recommended frames and cooldown


def recommend(outcomes: Iterable[Outcome], current: Setting | None) -> Recommendation:
    """Fewest errors; among equals, the frames/cooldown whose good thresholds span widest,
    and the threshold in the middle of that span (the most margin both ways)."""
    table: dict[tuple[int, float], list[Outcome]] = {}
    for o in outcomes:
        table.setdefault((o.setting.consecutive_frames, o.setting.cooldown_s), []).append(o)
    least = min(o.errors for rows in table.values() for o in rows)

    def best_run(rows: list[Outcome]) -> list[Outcome]:
        rows = sorted(rows, key=lambda o: o.setting.threshold)
        runs = [list(g) for ok, g in itertools.groupby(rows, key=lambda o: o.errors == least) if ok]
        return max(runs, key=len, default=[])

    def preference(key: tuple[int, float]) -> tuple[int, int, float, int]:
        run = best_run(table[key])
        frames, cooldown = key
        same = current is not None and key == (current.consecutive_frames, current.cooldown_s)
        # widest run first, then the current setting, then the shortest cooldown/streak
        return (-len(run), 0 if same else 1, cooldown, frames)

    key = min((k for k in table if best_run(table[k])), key=preference)
    run = best_run(table[key])
    middle = run[(len(run) - 1) // 2]
    rows = sorted(table[key], key=lambda o: o.setting.threshold)
    return Recommendation(middle, (run[0].setting.threshold, run[-1].setting.threshold), rows)


def current_setting(config: AppConfig | None, event: EventType) -> Setting | None:
    if config is None or event not in config.detection:
        return None
    d = config.detection[event]
    return Setting(d.threshold, d.consecutive_frames, d.cooldown_s)


def scan_differences(reviewed: Reviewed, config: AppConfig | None) -> list[str]:
    """Where the scan's ROI/templates differ from the config: those results don't carry over."""
    if config is None:
        return []
    s = reviewed.session.settings
    notes: list[str] = []
    roi = config.capture.roi.get(s.event)
    if roi is not None and roi != s.roi:
        notes.append(f"ROI {_roi(s.roi)} (config: {_roi(roi)})")
    rule = config.detection.get(s.event)
    if rule is not None:
        scanned = sorted(Path(t).name for t in s.templates)
        configured = sorted(t.name for t in rule.templates)
        if scanned != configured:
            notes.append(f"templates {', '.join(scanned)} (config: {', '.join(configured)})")
    return notes


def report(reviews: Sequence[Reviewed], config: AppConfig | None, show: int = 8) -> str:
    """Human-readable evaluation of one event kind."""
    event = reviews[0].event
    current = current_setting(config, event)
    thresholds, frames, cooldowns = default_grid(reviews, current)
    outcomes = [
        evaluate(reviews, Setting(t, f, c))
        for t, f, c in itertools.product(thresholds, frames, cooldowns)
    ]
    rec = recommend(outcomes, current)
    any_outcome = outcomes[0]
    skipped = sum(1 for r in reviews for g in r.groups if g.truth is None and not g.spectating)
    spectating = sum(1 for r in reviews for g in r.groups if g.spectating)

    lines = [
        f"{event.value}: {len(reviews)} recording(s), {any_outcome.groups} reviewed stretches, "
        f"{any_outcome.truth} real events"
        + (f"; {skipped} fragments not reviewed" if skipped else "")
        + (f"; {spectating} spectating (left out)" if spectating else "")
    ]
    for r in reviews:
        notes = scan_differences(r, config)
        if notes:
            lines.append(f"  note: {r.name} was scanned with {'; '.join(notes)}.")
            lines.append(
                "        These results hold for the scan's ROI/templates; "
                "rescan to check the config's."
            )

    header = (
        f"  {'threshold':>9} {'frames':>6} {'cooldown':>8} | {'found':>5} {'exact':>9} "
        f"{'over':>4} {'under':>5} {'unknown':>7}"
    )

    def row(o: Outcome, mark: str = "") -> str:
        s = o.setting
        unknown = o.unreviewed + o.outside
        return (
            f"  {s.threshold:>9.2f} {s.consecutive_frames:>6} {s.cooldown_s:>7g}s | "
            f"{o.found:>5} {o.exact:>4}/{o.groups:<4} {o.over:>4} {o.under:>5} {unknown:>7}{mark}"
        )

    def mismatch_line(o: Outcome) -> str:
        if not o.mismatches:
            return ""
        many = len({name for name, *_ in o.mismatches}) > 1
        parts = [
            f"{name + ' ' if many else ''}{label}: found {n}, real {truth}"
            for name, label, n, truth in o.mismatches
        ]
        return "      wrong: " + "; ".join(parts)

    if current is not None:
        lines += ["", f"  config ({current}):", header]
        now = evaluate(reviews, current)
        lines.append(row(now))
        if m := mismatch_line(now):
            lines.append(m)

    ranked = sorted(outcomes, key=lambda o: (o.errors, -o.exact, o.setting.cooldown_s))
    if show > 0:
        lines += ["", f"  best {min(show, len(ranked))} of {len(ranked)} settings:", header]
        lines += [row(o) for o in ranked[:show]]

    lo, hi = rec.threshold_range
    best = rec.best
    span = f"same result from {lo:.2f} to {hi:.2f}" if hi > lo else "no margin either way"
    lines += [
        "",
        f"  recommended: {best.setting} ({span})",
    ]
    if m := mismatch_line(best):
        lines.append(m)
    lines.append(
        f"  errors by threshold at {best.setting.consecutive_frames} frames, "
        f"cooldown {best.setting.cooldown_s:g} s:"
    )
    lines.append("    " + " ".join(f"{o.setting.threshold:>5.2f}" for o in rec.by_threshold))
    lines.append("    " + " ".join(f"{o.errors:>5}" for o in rec.by_threshold))
    if best.spectating:
        lines.append(f"  {best.spectating} detection(s) fall in spectating fragments.")
    if best.outside + best.unreviewed:
        lines.append(
            f"  {best.outside + best.unreviewed} detection(s) fall where nobody reviewed: "
            "review those fragments to know."
        )
    return "\n".join(lines)


def find_reviews(paths: Iterable[Path], event: EventType | None) -> dict[EventType, list[Reviewed]]:
    """Review folders as given, or every `<stem>.<event>.review` next to a recording."""
    dirs: list[Path] = []
    for path in paths:
        if (path / SESSION_FILE).is_file():
            dirs.append(path)
            continue
        # a recording: its reviews sit next to it (the recording itself may be gone)
        siblings = sorted(p for p in path.parent.glob(f"{path.stem}.*.review") if p.is_dir())
        if not siblings and not path.is_file():
            raise ValueError(f"{path}: neither a review folder nor a recording")
        dirs += siblings
    grouped: dict[EventType, list[Reviewed]] = {}
    for d in dict.fromkeys(dirs):
        if not (d / SESSION_FILE).is_file():
            continue
        reviewed = load_reviewed(d)
        if event is None or reviewed.event is event:
            grouped.setdefault(reviewed.event, []).append(reviewed)
    if not grouped:
        raise ValueError("no reviews found" + (f" for {event.value}" if event else ""))
    return grouped


def _clock(seconds: float) -> str:
    m, s = divmod(seconds, 60)
    return f"{int(m)}:{s:04.1f}"


def _roi(roi: Roi) -> str:
    return f"{roi.x:g},{roi.y:g},{roi.w:g},{roi.h:g}"
