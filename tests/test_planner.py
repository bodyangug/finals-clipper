from __future__ import annotations

import pytest

from conftest import MakeEvent
from finals_clipper.events import EventType
from finals_clipper.planner import Window, plan_clips

ELIM = EventType.ELIMINATION
DEATH = EventType.DEATH
WIN = Window(pre_roll_s=8, post_roll_s=4)


def test_single_event_window(make_event: MakeEvent) -> None:
    [clip] = plan_clips([make_event(100)], merge_gap_s=10, default_window=WIN)
    assert (clip.start_s, clip.end_s) == (1092.0, 1104.0)  # make_event adds 1000 s to mono


def test_events_chain_by_the_previous_one(make_event: MakeEvent) -> None:
    # 100, 110, 124: each less than 15 s after the one before, so one clip with three kills.
    chain = [make_event(t) for t in (100, 110, 124, 139, 160)]
    clips = plan_clips(chain, merge_gap_s=15, default_window=WIN)
    assert [len(c.events) for c in clips] == [3, 1, 1]  # 139 is exactly 15 s later: new clip
    assert clips[0].counts == {ELIM: 3}
    assert (clips[0].start_s, clips[0].end_s) == (1092.0, 1128.0)


def test_clips_that_share_video_are_merged(make_event: MakeEvent) -> None:
    # Windows touch or overlap (100..104 and 103..115), then there are gaps before 117 and 132.
    events = [make_event(t) for t in (100, 111, 125, 140)]
    clips = plan_clips(events, merge_gap_s=0, default_window=WIN)
    assert [(c.start_s, c.end_s, len(c.events)) for c in clips] == [
        (1092.0, 1115.0, 2),
        (1117.0, 1129.0, 1),
        (1132.0, 1144.0, 1),
    ]
    touching = [make_event(t) for t in (100, 112, 124, 136)]
    [clip] = plan_clips(touching, merge_gap_s=0, default_window=WIN)
    assert (clip.start_s, clip.end_s, len(clip.events)) == (1092.0, 1140.0, 4)


def test_unsorted_input_is_sorted(make_event: MakeEvent) -> None:
    clips = plan_clips([make_event(200), make_event(100)], merge_gap_s=5, default_window=WIN)
    assert [c.events[0].at.mono for c in clips] == [1100.0, 1200.0]


def test_per_type_windows(make_event: MakeEvent) -> None:
    events = [make_event(100, DEATH), make_event(102, ELIM)]
    [clip] = plan_clips(
        events,
        merge_gap_s=10,
        default_window=WIN,
        windows={DEATH: Window(pre_roll_s=2, post_roll_s=1), ELIM: Window(12, 5)},
    )
    assert (clip.start_s, clip.end_s) == (1090.0, 1107.0)  # elim's pre-roll reaches further back


def test_bounds_clamp_the_window(make_event: MakeEvent) -> None:
    [clip] = plan_clips([make_event(-997)], merge_gap_s=10, default_window=WIN, bounds=(0.0, 6.0))
    assert (clip.start_s, clip.end_s) == (0.0, 6.0)  # the event is at mono = 3 s


def test_validation(make_event: MakeEvent) -> None:
    with pytest.raises(ValueError):
        Window(pre_roll_s=-1, post_roll_s=0)
    with pytest.raises(ValueError):
        plan_clips([make_event(1)], merge_gap_s=-1, default_window=WIN)
    with pytest.raises(ValueError):
        plan_clips([make_event(1)], merge_gap_s=1, default_window=WIN, bounds=(5, 5))
    assert plan_clips([], merge_gap_s=1, default_window=WIN) == []
