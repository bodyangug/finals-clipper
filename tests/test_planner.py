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


def test_merge_gap_chains_events_by_the_previous_one(make_event: MakeEvent) -> None:
    # 0, 10, 24: each less than 15 s after the one before, so one clip with three kills.
    chain = [make_event(t) for t in (100, 110, 124, 139, 160)]
    clips = plan_clips(chain, max_extension_s=10, default_window=WIN, merge_gap_s=15)
    assert [len(c.events) for c in clips] == [3, 1, 1]  # 139 is exactly 15 s later: new clip
    first, last = chain[0].at.mono, chain[2].at.mono
    assert (clips[0].start_s, clips[0].end_s) == (first - WIN.pre_roll_s, last + WIN.post_roll_s)
    with pytest.raises(ValueError, match="negative"):
        plan_clips(chain, max_extension_s=10, default_window=WIN, merge_gap_s=-1)


def test_merge_overlaps_chains_clips_that_share_video(make_event: MakeEvent) -> None:
    # 111 is too late for the first clip (max extension 10 s), but its pre-roll starts at
    # 103, inside the first clip (..104). 125 starts at 117, after 115: a gap, as is 140.
    events = [make_event(t) for t in (100, 111, 125, 140)]
    apart = plan_clips(events, max_extension_s=10, default_window=WIN)
    assert [(c.start_s, c.end_s) for c in apart] == [
        (1092.0, 1104.0),
        (1103.0, 1115.0),  # overlaps the first
        (1117.0, 1129.0),  # touches nothing: 1115 < 1117
        (1132.0, 1144.0),
    ]
    merged = plan_clips(events, max_extension_s=10, default_window=WIN, merge_overlaps=True)
    assert [(c.start_s, c.end_s, len(c.events)) for c in merged] == [
        (1092.0, 1115.0, 2),
        (1117.0, 1129.0, 1),
        (1132.0, 1144.0, 1),
    ]


def test_merge_overlaps_joins_touching_clips_and_keeps_going(make_event: MakeEvent) -> None:
    events = [make_event(t) for t in (100, 112, 124, 136)]  # each window touches the next
    [clip] = plan_clips(events, max_extension_s=0, default_window=WIN, merge_overlaps=True)
    assert (clip.start_s, clip.end_s, len(clip.events)) == (1092.0, 1140.0, 4)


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
