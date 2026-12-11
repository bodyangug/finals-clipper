from __future__ import annotations

import pytest

from conftest import MakeEvent
from finals_clipper.events import EventType
from finals_clipper.planner import Window, plan_clips

ELIM = EventType.ELIMINATION
DEATH = EventType.DEATH
WIN = Window(pre_roll_s=8, post_roll_s=4)


def test_single_event_window(make_event: MakeEvent) -> None:
    [clip] = plan_clips([make_event(100)], max_extension_s=10, default_window=WIN)
    assert (clip.start_s, clip.end_s) == (1092.0, 1104.0)  # make_event adds 1000 s to mono
    assert clip.duration_s == 12.0


def test_multikill_merges_and_spans_all_events(make_event: MakeEvent) -> None:
    events = [make_event(t) for t in (100, 103, 109)]
    [clip] = plan_clips(events, max_extension_s=10, default_window=WIN)
    assert clip.counts == {ELIM: 3}
    assert (clip.start_s, clip.end_s) == (1092.0, 1113.0)


def test_events_after_max_extension_start_a_new_clip(make_event: MakeEvent) -> None:
    events = [make_event(t) for t in (100, 110, 111)]
    clips = plan_clips(events, max_extension_s=10, default_window=WIN)
    assert [len(c.events) for c in clips] == [2, 1]


def test_unsorted_input_is_sorted(make_event: MakeEvent) -> None:
    clips = plan_clips([make_event(200), make_event(100)], max_extension_s=5, default_window=WIN)
    assert [c.events[0].at.mono for c in clips] == [1100.0, 1200.0]


def test_per_type_windows(make_event: MakeEvent) -> None:
    events = [make_event(100, DEATH), make_event(102, ELIM)]
    [clip] = plan_clips(
        events,
        max_extension_s=10,
        default_window=WIN,
        windows={DEATH: Window(pre_roll_s=2, post_roll_s=1), ELIM: Window(12, 5)},
    )
    assert (clip.start_s, clip.end_s) == (1090.0, 1107.0)  # elim's pre-roll reaches further back


def test_bounds_clamp_the_window(make_event: MakeEvent) -> None:
    [clip] = plan_clips(
        [make_event(-997)], max_extension_s=10, default_window=WIN, bounds=(0.0, 6.0)
    )  # mono = 3 s
    assert (clip.start_s, clip.end_s) == (0.0, 6.0)


def test_validation(make_event: MakeEvent) -> None:
    with pytest.raises(ValueError):
        Window(pre_roll_s=-1, post_roll_s=0)
    with pytest.raises(ValueError):
        plan_clips([make_event(1)], max_extension_s=-1, default_window=WIN)
    with pytest.raises(ValueError):
        plan_clips([make_event(1)], max_extension_s=1, default_window=WIN, bounds=(5, 5))
    assert plan_clips([], max_extension_s=1, default_window=WIN) == []
