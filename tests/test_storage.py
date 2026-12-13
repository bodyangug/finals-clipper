from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_review import make_session

from finals_clipper.config import AppConfig
from finals_clipper.events import EventType
from finals_clipper.media import VideoInfo
from finals_clipper.review.library import Library
from finals_clipper.review.store import SESSION_FILE, MissedMark, Verdict, review_dir_for
from finals_clipper.storage import GB, find_recordings, prune_recordings

KINDS = [EventType.ELIMINATION, EventType.ASSIST]
NOW = datetime(2026, 12, 20, 12, 0)


def recording(
    folder: Path, name: str, *, days_old: float, size: int = 10, scanned: bool = True,
    reviewed: bool = False,
) -> Path:  # fmt: skip
    video = folder / name
    video.write_bytes(b"v" * size)
    when = (NOW - timedelta(days=days_old)).timestamp()
    os.utime(video, (when, when))
    if scanned:
        session = make_session(video)
        if reviewed:
            session.candidates[0].verdict = Verdict.CONFIRMED
        out = review_dir_for(video, EventType.ELIMINATION)
        out.mkdir()
        session.save(out / SESSION_FILE)
    return video


def test_only_old_scanned_unreviewed_recordings_go(tmp_path: Path) -> None:
    old = recording(tmp_path, "old.mkv", days_old=10)
    recording(tmp_path, "new.mkv", days_old=2)
    recording(tmp_path, "labelled.mkv", days_old=30, reviewed=True)
    recording(tmp_path, "unscanned.mkv", days_old=30, scanned=False)
    (tmp_path / "notes.txt").write_text("not a video")

    gone = prune_recordings([tmp_path], KINDS, keep_days=7, max_gb=0, now=NOW)

    assert [r.path.name for r in gone] == ["old.mkv"]
    assert not old.exists() and not review_dir_for(old, EventType.ELIMINATION).exists()
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == [
        "labelled.elimination.review", "labelled.mkv", "new.elimination.review", "new.mkv",
        "notes.txt", "unscanned.mkv",
    ]  # fmt: skip


def test_size_limit_takes_the_oldest_deletable_first(tmp_path: Path) -> None:
    recording(tmp_path, "a.mkv", days_old=5, size=400)
    recording(tmp_path, "b.mkv", days_old=4, size=400)
    recording(tmp_path, "c.mkv", days_old=3, size=400)
    recording(tmp_path, "labelled.mkv", days_old=9, size=400, reviewed=True)
    recording(tmp_path, "writing.mkv", days_old=0, size=400)  # may still be recorded

    limit = 1000 / GB  # 1000 bytes: 2000 now, the labelled and the fresh one stay
    dry = prune_recordings([tmp_path], KINDS, keep_days=0, max_gb=limit, now=NOW, dry_run=True)
    assert [r.path.name for r in dry] == ["a.mkv", "b.mkv", "c.mkv"]
    assert (tmp_path / "a.mkv").exists()  # a dry run deletes nothing

    gone = prune_recordings([tmp_path], KINDS, keep_days=0, max_gb=limit, now=NOW)
    assert [r.path.name for r in gone] == ["a.mkv", "b.mkv", "c.mkv"]
    assert prune_recordings([tmp_path], KINDS, keep_days=0, max_gb=0, now=NOW) == []


def test_an_added_mark_counts_as_reviewed(tmp_path: Path) -> None:
    video = recording(tmp_path, "marked.mkv", days_old=30)
    file = review_dir_for(video, EventType.ELIMINATION) / SESSION_FILE
    session = make_session(video)
    session.missed.append(MissedMark(t=42.0))
    session.save(file)
    [found] = find_recordings([tmp_path], KINDS)
    assert found.scanned and found.reviewed and not found.deletable


def test_library_shows_when_and_deletes_by_hand(tmp_path: Path) -> None:
    config = AppConfig.model_validate(
        {
            "clip": {"output_dir": str(tmp_path / "clips")},
            "capture": {"roi": {"elimination": {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.1}}},
            "detection": {"elimination": {"templates": ["t.png"]}},
            "storage": {"keep_days": 7},
        }
    )
    folder = tmp_path / "video"
    folder.mkdir()
    old = recording(folder, "old.mkv", days_old=10)
    labelled = recording(folder, "labelled.mkv", days_old=10, reviewed=True)
    lib = Library(
        [folder],
        lambda: config,
        prober=lambda p, **_: VideoInfo(1280, 720, 60.0, 30.0, "h264"),
        clock=lambda: NOW.timestamp(),
    )
    entries = {e["name"]: e for e in lib.listing()}
    assert entries["old.mkv"]["delete_at"] == (NOW - timedelta(days=3)).isoformat(
        timespec="minutes"
    )
    assert entries["labelled.mkv"]["delete_at"] is None
    disk = lib.disk()
    assert disk["recordings_size"] == 20 and disk["keep_days"] == 7

    assert lib.delete_recording(labelled) == {"deleted": "labelled.mkv", "review_kept": True}
    assert not labelled.exists() and review_dir_for(labelled, EventType.ELIMINATION).exists()
    assert lib.delete_recording(old)["review_kept"] is False
    assert not review_dir_for(old, EventType.ELIMINATION).exists()

    writing = recording(folder, "writing.mkv", days_old=0)
    with pytest.raises(ValueError, match="запись ещё идёт"):
        lib.delete_recording(writing)
