from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from finals_clipper.input_log import ALL_KEYS, MOUSE, InputRecorder, held_at
from finals_clipper.key_overlay import KeyOverlay, frames, layout, overlay_height, placement

if TYPE_CHECKING:
    from collections.abc import Sequence

    from finals_clipper.input_log import Key

T0 = datetime(2026, 12, 16, 20, 0, tzinfo=UTC)


class Keys:
    """What the fake keyboard holds, and whether the game is in front."""

    def __init__(self) -> None:
        self.held: set[str] = set()
        self.front = True
        self.now = T0.timestamp()
        self.asked = 0

    def read(self, keys: Sequence[Key]) -> set[str]:
        self.asked += 1
        return set(self.held)

    def recorder(self, keep_s: float = 180.0) -> InputRecorder:
        return InputRecorder(
            lambda: self.front, read=self.read, clock=lambda: self.now, keep_s=keep_s,
            background=False,
        )  # fmt: skip

    def at(self, s: float, rec: InputRecorder, *held: str) -> None:
        self.now = T0.timestamp() + s
        self.held = set(held)
        rec.poll()


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


def test_changes_are_kept_from_the_clip_start_with_keys_already_held() -> None:
    keys = Keys()
    rec = keys.recorder()
    rec.start()
    keys.at(1, rec, "W")
    keys.at(2, rec, "W", "Shift")
    keys.at(5, rec, "Shift", "LMB")
    keys.at(5.5, rec, "Shift")
    keys.at(9, rec)
    # A clip from 3 s to 6 s: W and Shift were already held when it starts.
    assert rec.between(at(3), at(6)) == [
        (0.0, "Shift", True), (0.0, "W", True),
        (2.0, "LMB", True), (2.0, "W", False), (2.5, "LMB", False),
    ]  # fmt: skip


def test_nothing_is_read_while_the_game_is_not_in_front() -> None:
    keys = Keys()
    rec = keys.recorder()
    rec.start()
    keys.at(1, rec, "W")
    keys.front = False  # alt-tab: typing in a chat is not the game's
    keys.at(2, rec, "W", "A")
    asked = keys.asked
    keys.at(3, rec, "S")
    assert keys.asked == asked  # not even asked
    keys.front = True
    keys.at(4, rec, "D")
    assert rec.between(at(0), at(10)) == [
        (1.0, "W", True), (2.0, "W", False), (4.0, "D", True),
    ]  # fmt: skip


def test_old_changes_are_dropped_and_a_new_match_starts_clean() -> None:
    keys = Keys()
    rec = keys.recorder(keep_s=10)
    rec.start()
    keys.at(1, rec, "W")
    keys.at(2, rec)
    keys.at(30, rec, "D")
    assert rec.between(at(0), at(40)) == [(30.0, "D", True)]
    rec.stop()  # the match ended: all let go
    assert rec.between(at(0), at(40))[-1] == (30.0, "D", False)
    rec.start()
    assert rec.between(at(0), at(40)) == []


def test_held_at_follows_the_changes() -> None:
    changes = [(0.0, "W", True), (1.0, "LMB", True), (1.5, "LMB", False), (2.0, "W", False)]
    assert held_at(changes, 0.5) == {"W"}
    assert held_at(changes, 1.2) == {"W", "LMB"}
    assert held_at(changes, 1.5) == {"W"}
    assert held_at(changes, 3) == frozenset()


def test_the_overlay_has_every_key_once() -> None:
    boxes, width, height = layout()
    names = [b.name for b in boxes if b.name != "mouse"]
    assert sorted(names) == sorted(k.name for k in ALL_KEYS)
    assert len({k.vk for k in ALL_KEYS}) == len(ALL_KEYS)
    assert {k.name for k in MOUSE} <= set(names)
    assert width > height > 0


def test_overlay_pictures_and_frames() -> None:
    pic = KeyOverlay(overlay_height(1080))
    w, h = pic.size
    assert h == 194 and w % 2 == 0 and h % 2 == 0
    up, down = pic.image(frozenset()), pic.image(frozenset({"W"}))
    assert up.size == (w, h) and up.tobytes() != down.tobytes()
    changes = [(0.0, "W", True), (0.5, "W", False)]
    got = list(frames(changes, 1.0, 10, pic))
    assert len(got) == 11  # 1 s at 10 fps and a spare
    assert got[0] == got[4] == pic.rgba(frozenset({"W"}))
    assert got[5] == got[10] == pic.rgba(frozenset())


def test_placement() -> None:
    video, size = (1920, 1080), (400, 200)
    assert placement(video, size, "bottom-left") == (32, 1080 - 200 - 32)
    assert placement(video, size, "top-right") == (1920 - 400 - 32, 32)
    assert placement(video, size, "middle-left") == (32, round(1080 * 0.58 - 100))


def test_the_keys_of_a_whole_match_are_kept_for_its_cuts_after_it() -> None:
    from finals_clipper.input_log import KEEP_S

    assert KEEP_S >= 30 * 60  # a long match, cut after it ends
