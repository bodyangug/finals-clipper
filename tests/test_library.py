from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pytest

from conftest import h264
from finals_clipper.config import AppConfig, load_config
from finals_clipper.events import EventType
from finals_clipper.media import MediaError, VideoInfo, probe
from finals_clipper.process import read_sidecars
from finals_clipper.review.cut import cut_reviewed
from finals_clipper.review.library import BROKEN_DIR, Library, repair_recording, scan_recording
from finals_clipper.review.store import (
    SESSION_FILE,
    Candidate,
    CandidateEvent,
    MissedMark,
    ReviewSession,
    Verdict,
    review_dir_for,
)

ELIM, ASSIST = EventType.ELIMINATION, EventType.ASSIST
needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not on PATH"
)
LATER = 4e9  # a clock long after every test file was written


def info(cut_off: bool = False) -> VideoInfo:
    return VideoInfo(1280, 720, 0.0 if cut_off else 60.0, 30.0, "h264", cut_off=cut_off)


def bare_config(tmp_path: Path) -> AppConfig:
    return AppConfig.model_validate({"clip": {"output_dir": str(tmp_path / "clips")}})


def test_listing_resolve_and_states(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "old.mp4").write_bytes(b"x")
    (b / "cut.mkv").write_bytes(b"y")
    (b / "cut.repairing.mkv").write_bytes(b"half a repair")
    (b / "readme.txt").write_text("no")
    (b / "sub").mkdir()
    (b / "sub" / "deep.mkv").write_bytes(b"z")
    probes = {"old.mp4": info(), "cut.mkv": info(cut_off=True)}
    lib = Library(
        [a, b, tmp_path / "missing"],
        lambda: bare_config(tmp_path),
        prober=lambda p, **_: probes[p.name],
        clock=lambda: LATER,
    )
    names = sorted(p.name for _, p in lib.recordings())
    assert names == ["cut.mkv", "old.mp4"]
    entries = {e["name"]: e for e in lib.listing()}
    assert entries["cut.mkv"]["cut_off"] and entries["cut.mkv"]["key"] == "1/cut.mkv"
    assert entries["old.mp4"]["duration_s"] == 60.0 and entries["old.mp4"]["kinds"] == {}

    assert lib.resolve(1, "cut.mkv") == b / "cut.mkv"
    for folder, name in ((1, "readme.txt"), (1, "../a/old.mp4"), (5, "x.mkv"), (0, "cut.mkv")):
        with pytest.raises(KeyError):
            lib.resolve(folder, name)

    fresh = Library([a], lambda: bare_config(tmp_path), prober=lambda p, **_: info())
    assert fresh.listing()[0]["writing"]  # just written: OBS may still be recording
    with pytest.raises(ValueError, match="still being written"):
        fresh.start(a / "old.mp4", "scan")


def test_jobs_run_one_at_a_time_and_report_errors(tmp_path: Path) -> None:
    (tmp_path / "ok.mkv").write_bytes(b"x")
    (tmp_path / "bad.mkv").write_bytes(b"y")
    ran: list[str] = []
    changed: list[str] = []

    def scanner(path: Path, config: AppConfig, *, progress: object) -> dict[EventType, object]:
        ran.append(path.name)
        if path.name == "bad.mkv":
            raise ValueError("no frames")
        return {}

    lib = Library(
        [tmp_path],
        lambda: bare_config(tmp_path),
        scanner=scanner,  # type: ignore[arg-type]
        prober=lambda p, **_: info(),
        clock=lambda: LATER,
    )
    lib.on_change = lambda p: changed.append(p.name)
    first = lib.start(tmp_path / "ok.mkv", "scan")
    assert first["state"] in ("queued", "running")
    lib.start(tmp_path / "bad.mkv", "scan")
    lib.wait(10)
    assert ran == ["ok.mkv", "bad.mkv"] and changed == ["ok.mkv", "bad.mkv"]
    assert lib.job(tmp_path / "ok.mkv") == {
        "action": "scan",
        "state": "done",
        "stage": "",
        "share": 0.0,
        "error": None,
        "result": None,
    }
    failed = lib.job(tmp_path / "bad.mkv")
    assert failed is not None and failed["state"] == "error"
    assert failed["error"] == "ValueError: no frames"
    with pytest.raises(ValueError):
        lib.start(tmp_path / "ok.mkv", "delete")


# --- on real video -----------------------------------------------------------------------

POPUP_AT = (520, 380)
POPUPS = {ELIM: [(3.0, 4.5), (22.0, 23.5)], ASSIST: [(10.0, 11.5)]}
DEAD = (20.0, 26.0)  # the death bar is up: the kill at 22 s is a spectated teammate's


def popup(word: str) -> np.ndarray:
    img = np.full((70, 240, 3), 20, dtype=np.uint8)
    cv2.rectangle(img, (3, 3), (236, 66), (0, 200, 255), 3)
    cv2.putText(img, word, (14, 47), cv2.FONT_HERSHEY_DUPLEX, 1.0, (255, 255, 255), 2)
    return img


@pytest.fixture(scope="module")
def match(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """`(video, config.toml)`: kills, an assist, and a death screen over the second kill."""
    root = tmp_path_factory.mktemp("library")
    (root / "templates").mkdir()
    for kind, word in ((ELIM, "ELIMINATED"), (ASSIST, "ASSIST")):
        img = popup(word)
        cv2.imencode(".png", img)[1].tofile(root / f"{kind.value}.png")
        cv2.imencode(".png", img[10:60, 10:230])[1].tofile(root / "templates" / f"{kind.value}.png")
        # The score row's word: the synthetic popups have no yellow row, as a teammate's.
        row = np.zeros((30, 160), np.uint8)
        cv2.putText(row, word, (4, 24), cv2.FONT_HERSHEY_DUPLEX, 0.7, 255, 2)
        cv2.imencode(".png", row)[1].tofile(root / "templates" / f"row_{kind.value}.png")

    def on(times: list[tuple[float, float]]) -> str:
        return "+".join(f"between(t,{a},{b})" for a, b in times)

    top = round(0.931 * 720)
    graph = (
        f"[0][1]overlay={POPUP_AT[0]}:{POPUP_AT[1]}:enable='{on(POPUPS[ELIM])}'[a];"
        f"[a][2]overlay={POPUP_AT[0]}:{POPUP_AT[1]}:enable='{on(POPUPS[ASSIST])}',"
        f"drawbox=x=0:y={top}:w=iw:h=ih-{top}:color=0xCF314B@1:t=fill:enable='{on([DEAD])}'"
    )
    video = root / "2026-12-11 22-00-00.mkv"
    args = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=30",
        "-i", str(root / "elimination.png"), "-i", str(root / "assist.png"),
        "-filter_complex", graph,
        "-c:v", h264(), "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "30", str(video),
    ]  # fmt: skip
    subprocess.run(args, check=True)
    config = root / "config.toml"
    config.write_text(
        """
[capture.roi.elimination]
x = 0.35
y = 0.45
w = 0.3
h = 0.2

[capture.roi.assist]
x = 0.35
y = 0.45
w = 0.3
h = 0.2

[detection.elimination]
templates = ["templates/elimination.png"]
threshold = 0.8
uncertain_low = 0.6
cooldown_s = 1.0

[detection.assist]
templates = ["templates/assist.png"]
threshold = 0.8
uncertain_low = 0.6
cooldown_s = 1.0

[clip]
output_dir = "clips"
""",
        encoding="utf-8",
    )
    return video, config


@needs_ffmpeg
def test_scan_recording_writes_a_session_per_kind(match: tuple[Path, Path]) -> None:
    video, config_path = match
    config = load_config(config_path)
    stages: list[str] = []
    sessions = scan_recording(video, config, progress=lambda s, d, t: stages.append(s))
    assert {"scan", "done"} <= set(stages)

    elim = sessions[ELIM]
    events = [(round(e.t, 1), e.dead) for c in elim.candidates for e in c.events]
    assert events == [(3.0, False), (22.0, True)]
    assert [round(e.t, 1) for c in sessions[ASSIST].candidates for e in c.events] == [10.0]
    for kind in (ELIM, ASSIST):
        assert ReviewSession.load(review_dir_for(video, kind) / SESSION_FILE) == sessions[kind]

    # Answers survive a rescan; the old file is kept.
    elim.candidates[0].verdict = Verdict.CONFIRMED
    elim.save(review_dir_for(video, ELIM) / SESSION_FILE)
    again = scan_recording(video, config, [ELIM], now=lambda: datetime(2026, 12, 12, 1, 2, 3))
    assert again[ELIM].candidates[0].verdict is Verdict.CONFIRMED
    assert (review_dir_for(video, ELIM) / "review.20261212-010203.json").exists()


@needs_ffmpeg
def test_reviewed_recording_is_cut_into_playable_clips(
    match: tuple[Path, Path], tmp_path: Path
) -> None:
    """Scan, answer like a person would, cut: the spectated kill is left out, a missed one is in."""
    video, config_path = match
    config = load_config(config_path)
    sessions = scan_recording(video, config)
    for kind, session in sessions.items():
        for c in session.candidates:
            dead = any(e.dead for e in c.events)
            c.verdict, c.kills = (Verdict.SPECTATING if dead else Verdict.CONFIRMED), None
        if kind is ELIM:
            session.missed = [MissedMark(t=16.0)]
        session.save(review_dir_for(video, kind) / SESSION_FILE)

    out = tmp_path / "clips"
    results = cut_reviewed(video, config, output_dir=out, now=lambda: datetime(2026, 12, 12))
    # 3 s kill and 10 s assist merge (12 s pre-roll); the missed kill at 16 s joins them too.
    assert [r.planned.counts for r in results] == [{ELIM: 2, ASSIST: 1}]
    [(path, sidecar)] = list(read_sidecars(out))
    assert [round(e.source_t_s, 1) for e in sidecar.events] == [3.0, 10.0, 16.0]
    clip = probe(path.with_name(sidecar.clip))
    assert clip.width == 1280 and 18.0 < clip.duration_s < 21.5
    assert all(r.skipped for r in cut_reviewed(video, config, output_dir=out))

    # The clips page lists it, linked back to the recording, and serves only real clips.
    library = Library([video.parent], lambda: config, output_dir=out)
    listing = library.all_clips()
    [entry] = listing["clips"]
    assert entry["source_key"] == f"0/{video.name}" and entry["counts"] == {
        "elimination": 2,
        "assist": 1,
    }
    assert [e["kind"] for e in entry["events"]] == ["elimination", "assist", "elimination"]
    assert listing["total_size"] == entry["size"] > 0
    assert library.clip_in_folder(entry["file"]) == (out / entry["file"]).resolve()
    (out / "notes.mp4").write_bytes(b"no sidecar")
    for bad in ("notes.mp4", "../" + video.name, entry["file"].replace(".mp4", ".json"), "x.mp4"):
        with pytest.raises(KeyError):
            library.clip_in_folder(bad)
    with pytest.raises(KeyError):
        library.delete_clip("notes.mp4")  # not a clip: left alone
    library.delete_clip(entry["file"])
    assert library.all_clips()["clips"] == [] and (out / "notes.mp4").exists()
    assert not list(out.rglob("*.json"))


@needs_ffmpeg
def test_repair_remuxes_a_cut_off_recording(tmp_path: Path) -> None:
    args = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=6",
        "-c:v", h264(), "-preset", "ultrafast", "-g", "30", "-f", "matroska", "pipe:1",
    ]  # fmt: skip
    data = subprocess.run(args, check=True, capture_output=True).stdout
    video = tmp_path / "cut.mkv"
    video.write_bytes(data[: len(data) * 2 // 3])
    review = review_dir_for(video, ELIM)
    review.mkdir()
    assert probe(video, measure_cut_off=False).cut_off

    shares: list[float] = []
    moved = repair_recording(video, progress=lambda s, d, t: shares.append(d), duration_s=4.0)
    assert moved == tmp_path / BROKEN_DIR / "cut.mkv" and moved.exists()
    fixed = probe(video, measure_cut_off=False)
    assert not fixed.cut_off and 2.0 < fixed.duration_s < 5.9
    assert review.is_dir()  # the reviews stay with the name
    assert shares


def test_candidate_events_default_to_alive() -> None:
    c = Candidate(
        id=1,
        start_s=0,
        end_s=5,
        events=[CandidateEvent(kind=ELIM, t=2.0, confidence=0.9)],
        peak_score=0.9,
    )
    assert not c.events[0].dead and c.segment == ""


def test_preview_frame_is_the_surest_own_kill_and_cached(tmp_path: Path) -> None:
    video = tmp_path / "match.mkv"
    video.write_bytes(b"x")
    config = AppConfig.model_validate(
        {
            "clip": {"output_dir": str(tmp_path / "clips")},
            "capture": {
                "roi": {
                    "elimination": {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.1},
                    "assist": {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.1},
                }
            },
            "detection": {
                "elimination": {"templates": ["e.png"], "threshold": 0.8},
                "assist": {"templates": ["a.png"], "threshold": 0.8},
            },
        }
    )
    made: list[float] = []

    def thumbnailer(path: Path, at: float, dest: Path) -> None:
        made.append(at)
        dest.write_bytes(b"\xff\xd8jpeg")

    lib = Library(
        [tmp_path],
        lambda: config,
        prober=lambda p, **_: info(),
        clock=lambda: LATER,
        cache_dir=tmp_path / "cache",
        thumbnailer=thumbnailer,
    )
    assert lib.preview_time(video) == pytest.approx(20.0)  # not scanned: a third in

    def session(kind: EventType, events: list[CandidateEvent]) -> None:
        s = ReviewSession.model_validate(
            {
                "created_at": "2026-12-12T10:00:00",
                "video": {"path": str(video), "width": 1280, "height": 720,
                          "duration_s": 60, "fps": 30, "codec": "h264"},
                "settings": {"event": kind.value, "roi": {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.1},
                             "region_px": [512, 360, 768, 432], "templates": [],
                             "candidate_threshold": 0.6, "working_threshold": 0.8,
                             "consecutive_frames": 2, "cooldown_s": 1.2, "fps": 30,
                             "pre_roll_s": 8, "post_roll_s": 4, "max_extension_s": 10},
                "candidates": [{"id": 1, "start_s": 0, "end_s": 60, "events":
                                [e.model_dump() for e in events], "peak_score": 0.99}],
            }
        )  # fmt: skip
        out = review_dir_for(video, kind)
        out.mkdir(exist_ok=True)
        s.save(out / SESSION_FILE)

    session(ASSIST, [CandidateEvent(kind=ASSIST, t=5.0, confidence=0.99)])
    session(
        ELIM,
        [
            CandidateEvent(kind=ELIM, t=10.0, confidence=0.90),
            CandidateEvent(kind=ELIM, t=30.0, confidence=0.97),
            CandidateEvent(kind=ELIM, t=40.0, confidence=0.99, dead=True),  # a teammate's
        ],
    )
    assert lib.preview_time(video) == pytest.approx(30.6)

    first = lib.thumbnail(video)
    assert (
        first.read_bytes().startswith(b"\xff\xd8") and first.parent == tmp_path / "cache" / "thumbs"
    )
    assert lib.thumbnail(video) == first and made == [30.6]  # cached: one ffmpeg run

    off = Library([tmp_path], lambda: config, prober=lambda p, **_: info())
    with pytest.raises(MediaError):
        off.thumbnail(video)


def _session(video: Path, kind: EventType) -> None:
    s = ReviewSession.model_validate(
        {
            "created_at": "2026-12-12T10:00:00",
            "video": {"path": str(video), "width": 1280, "height": 720,
                      "duration_s": 60, "fps": 30, "codec": "h264"},
            "settings": {"event": kind.value, "roi": {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.1},
                         "region_px": [512, 360, 768, 432], "templates": [],
                         "candidate_threshold": 0.6, "working_threshold": 0.8,
                         "consecutive_frames": 2, "cooldown_s": 1.2, "fps": 30,
                         "pre_roll_s": 8, "post_roll_s": 4, "max_extension_s": 10},
        }
    )  # fmt: skip
    out = review_dir_for(video, kind)
    out.mkdir(exist_ok=True)
    s.save(out / SESSION_FILE)


def test_a_renamed_recording_keeps_its_scans_labels_and_clips(tmp_path: Path) -> None:
    from test_process import write_clip

    from finals_clipper.process import ClipSidecar

    rec = tmp_path / "rec"
    rec.mkdir()
    video = rec / "2026-12-14 15-30-00.mkv"
    video.write_bytes(b"match")
    (rec / "other.mkv").write_bytes(b"another")
    _session(video, ELIM)
    _session(video, ASSIST)
    out = tmp_path / "clips"
    clip = write_clip(out / "2026-12-14", "c1", 10, datetime(2026, 12, 14, 15, 31))
    sidecar = ClipSidecar.model_validate_json(clip.with_suffix(".json").read_bytes())
    sidecar.model_copy(update={"source": str(video)}).save(clip.with_suffix(".json"))
    lib = Library([rec], lambda: bare_config(tmp_path), prober=lambda p, **_: info(),
                  clock=lambda: LATER, output_dir=out)  # fmt: skip

    for bad, why in [("", "пустое"), ("a/b", "нельзя"), ("con", "занято"), ("other", "уже есть")]:
        with pytest.raises(ValueError, match=why):
            lib.rename_recording(video, bad)

    target = lib.rename_recording(video, "  Тройной на мосту.mkv ")
    assert target == rec / "Тройной на мосту.mkv" and target.read_bytes() == b"match"
    assert not video.exists() and not review_dir_for(video, ELIM).exists()
    for kind in (ELIM, ASSIST):
        session = ReviewSession.load(review_dir_for(target, kind) / SESSION_FILE)
        assert session.video.path == str(target)  # a rescan finds its earlier answers
    assert review_dir_for(target, ELIM).is_dir() and review_dir_for(target, ASSIST).is_dir()
    [entry] = lib.clips(target)  # the clip still points at its recording
    assert entry["name"] == "c1.mp4"
    assert lib.rename_recording(target, "Тройной на мосту") == target  # same name: nothing to do


def test_a_renamed_clip_keeps_its_sidecar_and_shows_its_new_name(tmp_path: Path) -> None:
    from test_process import write_clip

    from finals_clipper.encode import folder_lock

    out = tmp_path / "clips"
    write_clip(out / "2026-12-14", "15-32-45_elim-x1_s10", 10, datetime(2026, 12, 14, 15, 32))
    write_clip(out / "2026-12-14", "taken", 5, datetime(2026, 12, 14, 15, 40))
    lib = Library([tmp_path], lambda: bare_config(tmp_path), output_dir=out)
    file = "2026-12-14/15-32-45_elim-x1_s10.mp4"

    with pytest.raises(ValueError, match="уже есть"):
        lib.rename_clip(file, "taken")
    with pytest.raises(ValueError, match="нельзя"):
        lib.rename_clip(file, 'what?"')
    done = lib.rename_clip(file, "Эйс с крыши.mp4")
    assert done == {"file": "2026-12-14/Эйс с крыши.mp4", "name": "Эйс с крыши.mp4",
                    "title": "Эйс с крыши"}  # fmt: skip
    titles = {c["name"]: c["title"] for c in lib.all_clips()["clips"]}
    assert titles == {"Эйс с крыши.mp4": "Эйс с крыши", "taken.mp4": None}
    assert not (out / "2026-12-14" / "15-32-45_elim-x1_s10.json").exists()

    with folder_lock(out) as mine:  # a re-encoding pass: clips are rewritten by name
        assert mine
        with pytest.raises(ValueError, match="сжимаются"):
            lib.rename_clip(done["file"], "later")
        with pytest.raises(ValueError, match="сжимаются"):
            lib.delete_clip(done["file"])
    lib.delete_clip(done["file"])
    assert [c["name"] for c in lib.all_clips()["clips"]] == ["taken.mp4"]
