from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from conftest import MakeEvent, ts
from finals_clipper.clips import (
    ClipPolicy,
    ClipRequest,
    ClipScheduler,
    clip_relative_path,
    move_clip,
)
from finals_clipper.events import EventType

ELIM = EventType.ELIMINATION
DEATH = EventType.DEATH
POLICY = ClipPolicy(post_roll_s=4.0, max_chain_s=10.0, merge_gap_s=4.0)
TEMPLATE = "{time}_{event}-x{count}"


# --- scheduling -------------------------------------------------------------------------


def test_single_event_is_saved_after_post_roll(make_event: MakeEvent) -> None:
    scheduler = ClipScheduler(POLICY)
    scheduler.add(make_event(0))
    assert scheduler.pop_due(ts(3.99).mono) == []
    [clip] = scheduler.pop_due(ts(4).mono)
    assert clip.started_at == ts(0)
    assert scheduler.pending_count == 0


def test_multikill_extends_the_same_clip(make_event: MakeEvent) -> None:
    scheduler = ClipScheduler(POLICY)
    for t in (0, 2, 5):
        scheduler.add(make_event(t))
    assert scheduler.pending_count == 1
    assert scheduler.pop_due(ts(8.5).mono) == []  # would have been due at 4 s without merging
    [clip] = scheduler.pop_due(ts(9).mono)
    assert clip.counts == {ELIM: 3}


def test_extension_is_capped_and_later_events_start_a_new_clip(make_event: MakeEvent) -> None:
    scheduler = ClipScheduler(POLICY)
    for t in (0, 3, 6, 9, 10):  # 10 s is exactly the cap: still the same clip
        scheduler.add(make_event(t))
    scheduler.add(make_event(12))  # inside the post-roll window, but past the cap
    assert scheduler.pending_count == 2
    [first] = scheduler.pop_due(ts(14).mono)
    assert first.counts == {ELIM: 5}
    [second] = scheduler.pop_due(ts(16).mono)
    assert second.started_at == ts(12)


def test_with_a_merge_gap_events_chain_until_the_extension_ends(make_event: MakeEvent) -> None:
    scheduler = ClipScheduler(ClipPolicy(post_roll_s=4.0, max_chain_s=40.0, merge_gap_s=15.0))
    for t in (0, 9.5, 20):  # each within 15 s of the previous one: one clip
        scheduler.add(make_event(t))
    assert scheduler.pending_count == 1
    assert scheduler.pop_due(ts(34.9).mono) == []  # a kill at 34.9 s could still join
    [clip] = scheduler.pop_due(ts(35).mono)
    assert clip.counts == {ELIM: 3}

    for t in (100, 112, 124, 136):  # a chain longer than the 40 s extension
        scheduler.add(make_event(t))
    scheduler.add(make_event(145))  # within the gap, but past the extension
    assert scheduler.pending_count == 2
    [long] = scheduler.pop_due(ts(144).mono)  # 100 + 40 + 4: nothing can join any more
    assert long.counts == {ELIM: 4}
    scheduler.add(make_event(170))  # more than 15 s after 145: a clip of its own
    assert scheduler.pending_count == 2


def test_pop_all_returns_everything_waiting(make_event: MakeEvent) -> None:
    scheduler = ClipScheduler(POLICY)
    scheduler.add(make_event(0))
    scheduler.add(make_event(20))
    assert len(scheduler.pop_all()) == 2
    assert scheduler.pending_count == 0


def test_events_must_arrive_in_time_order(make_event: MakeEvent) -> None:
    scheduler = ClipScheduler(POLICY)
    scheduler.add(make_event(5))
    with pytest.raises(ValueError, match="time order"):
        scheduler.add(make_event(4))


def test_policy_validation() -> None:
    with pytest.raises(ValueError):
        ClipPolicy(post_roll_s=-1, max_chain_s=10, merge_gap_s=1)


# --- naming -----------------------------------------------------------------------------


def test_clip_name_uses_date_folder_time_and_count(make_event: MakeEvent) -> None:
    clip = ClipRequest((make_event(0), make_event(1), make_event(2)))
    assert clip_relative_path(clip, TEMPLATE, ".mp4") == Path("2026-12-11/16-20-05_elim-x3.mp4")


def test_mixed_clip_is_named_after_most_frequent_type(make_event: MakeEvent) -> None:
    clip = ClipRequest((make_event(0, DEATH), make_event(1), make_event(2)))
    assert clip.primary is ELIM
    path = clip_relative_path(clip, "{event}-x{count}_{events}", ".mkv")
    assert path.name == "elim-x2_elim-x2+death-x1.mkv"


def test_ties_go_to_the_higher_priority_type(make_event: MakeEvent) -> None:
    clip = ClipRequest((make_event(0, DEATH), make_event(1, EventType.ASSIST)))
    assert clip.primary is EventType.ASSIST


def test_any_kill_names_the_clip(make_event: MakeEvent) -> None:
    assist = EventType.ASSIST
    clip = ClipRequest((make_event(0, assist), make_event(1, ELIM), make_event(2, assist)))
    assert clip.primary is ELIM
    path = clip_relative_path(clip, "{event}-x{count}_{events}_s{score}", ".mp4", score=18)
    assert path.name == "elim-x1_elim-x1+assist-x2_s18.mp4"
    assert ClipRequest((make_event(0, assist), make_event(1, DEATH))).primary is assist


def test_empty_clip_is_rejected() -> None:
    with pytest.raises(ValueError):
        ClipRequest(())


# --- moving files -----------------------------------------------------------------------


def test_move_clip_creates_folders_and_avoids_overwriting(tmp_path: Path) -> None:
    dest = tmp_path / "out" / "2026-12-11" / "clip.mp4"
    for i in range(3):
        src = tmp_path / f"replay{i}.mp4"
        src.write_text(str(i))
        move_clip(src, dest)
    names = sorted(p.name for p in dest.parent.iterdir())
    assert names == ["clip-2.mp4", "clip-3.mp4", "clip.mp4"]
    assert dest.read_text() == "0"


def test_move_clip_retries_while_file_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "replay.mp4"
    src.write_text("x")
    real_move = shutil.move
    calls = {"n": 0}

    def flaky_move(a: Path, b: Path) -> object:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked by a player")
        return real_move(a, b)

    monkeypatch.setattr("finals_clipper.clips.shutil.move", flaky_move)
    sleeps: list[float] = []
    final = move_clip(src, tmp_path / "out.mp4", delay_s=0.1, sleep=sleeps.append)
    assert final.read_text() == "x"
    assert sleeps == [0.1, 0.1]


def test_move_clip_gives_up_after_all_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "replay.mp4"
    src.write_text("x")

    def locked(a: Path, b: Path) -> object:
        raise PermissionError("locked")

    monkeypatch.setattr("finals_clipper.clips.shutil.move", locked)
    with pytest.raises(PermissionError):
        move_clip(src, tmp_path / "out.mp4", attempts=2, sleep=lambda _: None)
    assert src.exists()


def test_a_move_that_fails_midway_leaves_no_half_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "Replay.mkv"
    src.write_bytes(b"x" * 100)
    dest = tmp_path / "clips" / "Replay.mkv"

    def full_disk(a: Path, b: Path) -> None:
        Path(b).write_bytes(b"x" * 10)  # copied part of it, then the drive filled up
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("finals_clipper.clips.shutil.move", full_disk)
    with pytest.raises(OSError, match="space"):
        move_clip(src, dest)
    assert src.read_bytes() == b"x" * 100 and not dest.exists()
