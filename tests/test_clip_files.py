from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import MakeEvent
from finals_clipper.clip_files import ClipSidecar, cut_clip, prune
from finals_clipper.config import AppConfig, ClipConfig, ScoringConfig
from finals_clipper.events import EventType
from finals_clipper.media import MediaError
from finals_clipper.planner import PlannedClip, score_events

ELIM, ASSIST = EventType.ELIMINATION, EventType.ASSIST
SCORING = ScoringConfig()

# --- scoring and naming --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kinds", "score"),
    [
        ([ELIM], 10),
        ([ELIM, ELIM], 30),  # 2 x 10 + 10
        ([ELIM] * 3, 55),  # 3 x 10 + 25
        ([ELIM] * 6, 110),  # the last bonus covers 4 and more
        ([ASSIST], 4),
        ([ASSIST, ELIM, ASSIST], 18),
        ([EventType.DEATH], 0),  # no points configured
    ],
)
def test_score_events(make_event: MakeEvent, kinds: list[EventType], score: int) -> None:
    events = [make_event(i, kind) for i, kind in enumerate(kinds)]
    assert score_events(events, SCORING) == score


def test_config_scoring_windows_and_score_placeholder() -> None:
    config = AppConfig.model_validate(
        {
            "clip": {
                "output_dir": "clips",
                "pre_roll_s": 9,
                "window": {"assist": {"pre_roll_s": 3}},
                "filename": "{time}_{event}-x{count}_s{score}",
            },
            "scoring": {"points": {"elimination": 5}, "multikill_bonus": [0, 1]},
        }
    )
    assert config.clip.window[ASSIST].pre_roll_s == 3
    assert config.clip.window[ASSIST].post_roll_s == 4  # its own default
    assert config.scoring.points == {ELIM: 5}
    with pytest.raises(ValueError, match="filename"):
        ClipConfig(output_dir=Path("c"), filename="{time}_{nope}")


def test_cut_clip_falls_back_to_mkv_and_never_overwrites(
    tmp_path: Path, make_event: MakeEvent
) -> None:
    config = AppConfig.model_validate(
        {"clip": {"output_dir": str(tmp_path), "filename": "{time}_{event}-x{count}_s{score}"}}
    )
    clip = PlannedClip((make_event(10), make_event(12)), start_s=1000.0, end_s=1016.0)

    def cutter(src: Path, dest: Path, start: float, end: float) -> float:
        if dest.suffix == ".mp4":
            raise MediaError("codec not supported in mp4")
        dest.write_bytes(b"clip")
        return start - 1.5  # the previous keyframe

    when = datetime(2026, 12, 11, 20, 0)
    paths = [
        cut_clip(Path("src.mkv"), clip, 30, config, tmp_path, when, when, cutter=cutter)[0]
        for _ in range(2)
    ]
    assert [p.relative_to(tmp_path).as_posix() for p in paths] == [
        "2026-12-11/16-20-15_elim-x2_s30.mkv",
        "2026-12-11/16-20-15_elim-x2_s30-2.mkv",
    ]
    sidecar = ClipSidecar.model_validate_json(paths[0].with_suffix(".json").read_bytes())
    assert sidecar.source_start_s == 998.5
    assert sidecar.planned_start_s == 1000.0
    assert [e.t_s for e in sidecar.events] == [11.5, 13.5]  # 1010 - 998.5, 1012 - 998.5
    assert sidecar.recorded_at == when + timedelta(seconds=998.5)
    assert not list(tmp_path.rglob("*.part*"))


def write_clip(folder: Path, name: str, score: int, created: datetime) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    clip = folder / f"{name}.mp4"
    clip.write_bytes(b"clip")
    ClipSidecar(
        clip=clip.name,
        created_at=created,
        recorded_at=created,
        score=score,
        counts={ELIM: 1},
        source="src.mkv",
        source_start_s=0,
        source_end_s=10,
        planned_start_s=0,
        events=[],
    ).save(clip.with_suffix(".json"))
    return clip


def test_prune_deletes_only_old_low_scoring_clips(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 12, 0)
    day = tmp_path / "2026-12-11"
    old_low = write_clip(day, "old_low", 10, now - timedelta(days=8))
    old_good = write_clip(day, "old_good", 30, now - timedelta(days=8))
    new_low = write_clip(day, "new_low", 10, now - timedelta(days=2))
    (day / "notes.json").write_text(json.dumps({"score": 0}))  # not a sidecar: ignored

    assert prune(tmp_path, keep_min_score=20, keep_low_days=7, now=now, dry_run=True) == [old_low]
    assert old_low.exists()
    assert prune(tmp_path, keep_min_score=20, keep_low_days=7, now=now) == [old_low]
    assert not old_low.exists() and not old_low.with_suffix(".json").exists()
    assert old_good.exists() and new_low.exists() and (day / "notes.json").exists()
    assert prune(tmp_path, keep_min_score=0, keep_low_days=7, now=now + timedelta(days=99)) == []


def test_a_renamed_clip_is_never_pruned(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 12, 0)
    day = tmp_path / "2026-12-11"
    named = write_clip(day, "named", 10, now - timedelta(days=30))
    named.write_bytes(b"x" * 500)
    sidecar_path = named.with_suffix(".json")
    sidecar = ClipSidecar.model_validate_json(sidecar_path.read_text(encoding="utf-8"))
    sidecar.title = "лучший флик"
    sidecar.save(sidecar_path)
    other = write_clip(day, "other", 10, now - timedelta(days=1))
    other.write_bytes(b"x" * 100)
    removed = prune(tmp_path, keep_min_score=20, keep_low_days=7, now=now, max_total_bytes=200)
    assert removed == [] and named.exists()  # nor does it count against the limit
    assert ScoringConfig().keep_min_score == 0  # and by default nothing is pruned by score


def test_prune_keeps_the_folder_under_its_size_limit(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 12, 0)
    day = tmp_path / "2026-12-11"
    best = write_clip(day, "best", 90, now - timedelta(days=30))
    old_mid = write_clip(day, "old_mid", 40, now - timedelta(days=5))
    new_mid = write_clip(day, "new_mid", 40, now - timedelta(days=1))
    low = write_clip(day, "low", 10, now - timedelta(days=1))
    for clip in (best, old_mid, new_mid, low):
        clip.write_bytes(b"x" * 100)

    def run(limit: int, *, dry_run: bool = False) -> list[Path]:
        return prune(
            tmp_path,
            keep_min_score=20,
            keep_low_days=7,
            now=now,
            max_total_bytes=limit,
            dry_run=dry_run,
        )

    assert run(400) == []  # fits exactly
    assert run(250, dry_run=True) == [low, old_mid]  # lowest score first, then the oldest
    assert all(c.exists() for c in (best, old_mid, new_mid, low))
    assert run(250) == [low, old_mid]
    assert not old_mid.exists() and not old_mid.with_suffix(".json").exists()
    assert run(0) == []  # no limit
    assert run(1) == [new_mid, best]  # the limit wins over the score in the end
