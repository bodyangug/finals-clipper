from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from conftest import MakeEvent, h264
from finals_clipper.__main__ import main
from finals_clipper.config import AppConfig, ClipConfig, ScoringConfig
from finals_clipper.events import EventType
from finals_clipper.media import MediaError, VideoInfo, probe
from finals_clipper.planner import PlannedClip, score_events
from finals_clipper.process import (
    ClipSidecar,
    cut_clip,
    process_recording,
    prune,
    read_sidecars,
    recording_start,
    score_tracks,
)
from finals_clipper.review.library import save_scan
from finals_clipper.review.store import SESSION_FILE, ReviewSession, review_dir_for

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


def test_recording_start_from_obs_name_or_mtime(tmp_path: Path) -> None:
    obs = tmp_path / "2026-12-11 16-20-05.mkv"
    obs.write_bytes(b"")
    assert recording_start(obs, 600) == datetime(2026, 12, 11, 16, 20, 5)

    other = tmp_path / "match.mkv"
    other.write_bytes(b"")
    end = datetime(2026, 12, 11, 18, 0, 0)
    os.utime(other, (end.timestamp(), end.timestamp()))
    assert recording_start(other, 600) == datetime(2026, 12, 11, 17, 50, 0)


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


# --- end to end on a synthetic recording ---------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not on PATH"
)

ELIM_AT, ASSIST_AT = (520, 300), (520, 520)  # popup positions in the 1280x720 video
ELIM_TIMES = [(5.0, 6.5), (8.0, 9.5)]  # a double kill: one clip
ASSIST_TIMES = [(25.0, 26.5)]


def make_popup(word: str) -> np.ndarray:
    img = np.full((70, 240, 3), 20, dtype=np.uint8)
    cv2.rectangle(img, (3, 3), (236, 66), (0, 200, 255), 3)
    cv2.putText(img, word, (14, 47), cv2.FONT_HERSHEY_DUPLEX, 1.0, (255, 255, 255), 2)
    return img


@pytest.fixture(scope="module")
def recording(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """`(video, config.toml)`: an OBS-named mkv with kill and assist popups, keyframes every 2 s."""
    root = tmp_path_factory.mktemp("process")
    templates = root / "templates"
    templates.mkdir()
    for word in ("ELIMINATED", "ASSIST"):
        popup = make_popup(word)
        cv2.imencode(".png", popup)[1].tofile(root / f"{word}.png")
        cv2.imencode(".png", popup[10:60, 10:230])[1].tofile(templates / f"{word}.png")

    def enable(times: list[tuple[float, float]]) -> str:
        return "+".join(f"between(t,{a},{b})" for a, b in times)

    video = root / "2026-12-11 16-20-05.mkv"
    graph = (
        f"[0][2]overlay={ELIM_AT[0]}:{ELIM_AT[1]}:enable='{enable(ELIM_TIMES)}'[v1];"
        f"[v1][3]overlay={ASSIST_AT[0]}:{ASSIST_AT[1]}:enable='{enable(ASSIST_TIMES)}'"
    )
    args = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=32",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=32",
        "-i", str(root / "ELIMINATED.png"), "-i", str(root / "ASSIST.png"),
        "-filter_complex", graph,
        "-c:v", h264(), "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
        "-c:a", "aac", "-shortest", str(video),
    ]  # fmt: skip
    subprocess.run(args, check=True)
    config = root / "config.toml"
    config.write_text(
        """
[capture.roi.elimination]
x = 0.38
y = 0.38
w = 0.24
h = 0.16

[capture.roi.assist]
x = 0.38
y = 0.69
w = 0.24
h = 0.16

[detection.elimination]
templates = ["templates/ELIMINATED.png"]
threshold = 0.8
uncertain_low = 0.6
cooldown_s = 1.0

[detection.assist]
templates = ["templates/ASSIST.png"]
threshold = 0.8
uncertain_low = 0.6
cooldown_s = 1.0

[clip]
pre_roll_s = 3.5
post_roll_s = 1
output_dir = "clips"
filename = "{time}_{event}-x{count}_s{score}"

[clip.window.assist]
pre_roll_s = 2
post_roll_s = 1
""",
        encoding="utf-8",
    )
    return video, config


@needs_ffmpeg
def test_process_cuts_scored_clips_with_sidecars(
    recording: tuple[Path, Path], tmp_path: Path
) -> None:
    from finals_clipper.config import load_config

    video, config_path = recording
    config = load_config(config_path)
    out = tmp_path / "clips"
    cut_day = datetime(2026, 12, 1, 12, 0)
    stages: list[str] = []

    def keep_scan(info: VideoInfo, tracks: dict[EventType, Any], fps: float) -> None:
        save_scan(video, info, tracks, config, fps=fps)

    result = process_recording(
        video,
        config,
        output_dir=out,
        progress=lambda s, d, t: stages.append(s),
        now=lambda: cut_day,
        on_scored=keep_scan,
    )
    # The same pass left the recording scanned for review: no second scan needed.
    scanned = {
        kind: [round(e.t, 1) for c in ReviewSession.load(
            review_dir_for(video, kind) / SESSION_FILE).candidates for e in c.events]
        for kind in (ELIM, ASSIST)
    }  # fmt: skip
    assert scanned == {ELIM: [5.0, 8.0], ASSIST: [25.0]}

    assert [(e.kind, round(e.at.mono, 1)) for e in result.events] == [
        (ELIM, 5.0),
        (ELIM, 8.0),
        (ASSIST, 25.0),
    ]
    assert {"scan", "cut"} <= set(stages)
    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*.mp4"))
    assert names == ["2026-12-11/16-20-10_elim-x2_s30.mp4", "2026-12-11/16-20-30_assist-x1_s4.mp4"]

    sidecars = {s.clip: s for _, s in read_sidecars(out)}
    double = sidecars["16-20-10_elim-x2_s30.mp4"]
    assert double.planned_start_s == pytest.approx(1.5, abs=0.05)
    assert double.source_start_s == pytest.approx(0.0, abs=0.05)  # keyframe before 1.5 s
    assert [e.t_s for e in double.events] == pytest.approx([5.0, 8.0], abs=0.1)
    assist = sidecars["16-20-30_assist-x1_s4.mp4"]
    assert assist.source_start_s == pytest.approx(22.0, abs=0.05)  # keyframe before 23 s
    assert [e.t_s for e in assist.events] == pytest.approx([3.0], abs=0.1)
    late = assist.recorded_at - datetime(2026, 12, 11, 16, 20, 27)  # 16:20:05 + 22 s
    assert abs(late.total_seconds()) < 0.05
    clip_len = probe(out / "2026-12-11" / assist.clip).duration_s
    assert clip_len == pytest.approx(26.0 - 22.0, abs=0.2)  # keyframe to the planned end

    # A second run finds the clips it already cut and adds nothing.
    again = process_recording(video, config, output_dir=out)
    assert [c.skipped for c in again.clips] == [True, True]
    assert len(list(out.rglob("*.mp4"))) == 2

    # The assist clip (score 4) is low; a week after cutting, prune removes it.
    removed = prune(out, keep_min_score=20, keep_low_days=7, now=cut_day + timedelta(days=8))
    assert [p.name for p in removed] == [assist.clip]


@needs_ffmpeg
def test_threads_give_the_same_scores(recording: tuple[Path, Path]) -> None:
    from finals_clipper.config import load_config

    video, config_path = recording
    config = load_config(config_path)
    info = probe(video)
    kinds = list(config.detection)
    one = score_tracks(video, info, config, kinds, fps=30, threads=1)
    many = score_tracks(video, info, config, kinds, fps=30, threads=4)
    assert one.keys() == many.keys()
    for kind in kinds:
        assert one[kind].size > 100 and np.array_equal(one[kind], many[kind])


@needs_ffmpeg
def test_cli_process_dry_run(
    recording: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    video, config_path = recording
    out = tmp_path / "clips"
    args = ["--config", str(config_path), "process", str(video), "--out", str(out), "--dry-run"]
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "2 elimination, 1 assist; 2 clips" in text
    assert "score  30" in text and "dry run" in text
    assert not out.exists()
