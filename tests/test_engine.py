from __future__ import annotations

from collections.abc import Sequence

import pytest
from conftest import ts

from finals_clipper.engine import EventEngine, EventRule
from finals_clipper.events import EventType, GameEvent

ELIM = EventType.ELIMINATION
DEATH = EventType.DEATH
FRAME = 1 / 30


def make_engine(
    consecutive: int = 2, cooldown: float = 1.2, threshold: float = 0.8, **extra: EventRule
) -> EventEngine:
    rules = {ELIM: EventRule(threshold, consecutive, cooldown)}
    rules.update({EventType(k): v for k, v in extra.items()})
    return EventEngine(rules)


def run(
    engine: EventEngine, scores: Sequence[float | None], kind: EventType = ELIM, start: float = 0.0
) -> list[GameEvent]:
    """Feed one score per frame at 30 fps and collect everything that fires."""
    fired: list[GameEvent] = []
    for i, score in enumerate(scores):
        fired += engine.feed(ts(start + i * FRAME), {kind: score})
    return fired


def test_fires_after_required_consecutive_frames() -> None:
    engine = make_engine(consecutive=3)
    assert engine.feed(ts(0), {ELIM: 0.9}) == []
    assert engine.feed(ts(FRAME), {ELIM: 0.9}) == []
    fired = engine.feed(ts(2 * FRAME), {ELIM: 0.95})
    assert len(fired) == 1
    assert fired[0].kind is ELIM


def test_event_is_stamped_at_streak_start_with_peak_confidence() -> None:
    engine = make_engine(consecutive=3)
    fired = run(engine, [0.1, 0.85, 0.97, 0.9])
    assert len(fired) == 1
    assert fired[0].at == ts(FRAME)  # first frame above threshold, not the confirming one
    assert fired[0].confidence == pytest.approx(0.97)


def test_short_spikes_never_fire() -> None:
    engine = make_engine(consecutive=3)
    assert run(engine, [0.9, 0.9, 0.1, 0.9, 0.1, 0.9, 0.9, 0.2]) == []


def test_threshold_is_inclusive() -> None:
    assert len(run(make_engine(), [0.8, 0.8])) == 1


def test_popup_held_on_screen_fires_once() -> None:
    assert len(run(make_engine(), [0.9] * 120)) == 1  # 4 s on screen


def test_new_popup_after_cooldown_fires_again() -> None:
    engine = make_engine(cooldown=1.2)
    scores: Sequence[float | None] = [0.9] * 15 + [0.0] * 30 + [0.9] * 15  # 2nd popup at 1.5 s
    fired = run(engine, scores)
    assert len(fired) == 2
    assert fired[1].at == ts(45 * FRAME)


def test_flicker_within_cooldown_is_swallowed_for_good() -> None:
    engine = make_engine(cooldown=1.2)
    # Popup, a two-frame dropout (explosion over the text), then the same popup again
    # for 3 s: the reappearance must not fire, neither at once nor after the cooldown.
    scores: Sequence[float | None] = [0.9] * 10 + [0.1] * 2 + [0.9] * 90
    assert len(run(engine, scores)) == 1


def test_none_and_missing_scores_count_as_misses() -> None:
    engine = make_engine()
    assert run(engine, [0.9, None, 0.9, None]) == []
    engine.reset()
    engine.feed(ts(0), {ELIM: 0.9})
    assert engine.feed(ts(FRAME), {}) == []
    assert engine.feed(ts(2 * FRAME), {ELIM: 0.9}) == []


def test_long_gap_between_frames_breaks_the_streak() -> None:
    engine = make_engine()
    engine.feed(ts(0), {ELIM: 0.9})
    assert engine.feed(ts(5), {ELIM: 0.9}) == []  # 5 s later, e.g. after alt-tab
    assert len(engine.feed(ts(5 + FRAME), {ELIM: 0.9})) == 1


def test_event_types_are_tracked_independently() -> None:
    engine = make_engine(death=EventRule(threshold=0.7, consecutive_frames=2, cooldown_s=1.0))
    assert engine.event_types == {ELIM, DEATH}
    engine.feed(ts(0), {ELIM: 0.9, DEATH: 0.1})
    fired = engine.feed(ts(FRAME), {ELIM: 0.9, DEATH: 0.75})
    assert [e.kind for e in fired] == [ELIM]
    fired = engine.feed(ts(2 * FRAME), {ELIM: 0.9, DEATH: 0.75})
    assert [e.kind for e in fired] == [DEATH]


def test_unknown_event_types_are_ignored() -> None:
    engine = make_engine()
    assert engine.feed(ts(0), {EventType.CASHOUT: 1.0}) == []


def test_reset_clears_cooldown() -> None:
    engine = make_engine(cooldown=10)
    assert len(run(engine, [0.9, 0.9])) == 1
    engine.reset()
    assert len(run(engine, [0.9, 0.9], start=1.0)) == 1


def test_frames_must_be_in_time_order() -> None:
    engine = make_engine()
    engine.feed(ts(1), {ELIM: 0.9})
    with pytest.raises(ValueError, match="time order"):
        engine.feed(ts(0.5), {ELIM: 0.9})


def test_rule_validation() -> None:
    with pytest.raises(ValueError, match="consecutive_frames"):
        EventRule(threshold=0.8, consecutive_frames=0, cooldown_s=1.0)
    with pytest.raises(ValueError, match="cooldown_s"):
        EventRule(threshold=0.8, consecutive_frames=1, cooldown_s=-1.0)
