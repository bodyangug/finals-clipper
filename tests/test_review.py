from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import threading
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import cv2
import numpy as np
import pytest

from conftest import h264
from finals_clipper.config import AppConfig, Roi
from finals_clipper.events import EventType
from finals_clipper.media import (
    MediaError,
    PixelRegion,
    VideoInfo,
    extract_frame,
    read_roi_frames,
)
from finals_clipper.process import ClipSidecar
from finals_clipper.review.library import Library
from finals_clipper.review.scan import ScanOptions, find_events, scan_video
from finals_clipper.review.server import LibraryApp, ReviewApp, parse_range
from finals_clipper.review.store import (
    SCORES_FILE,
    SESSION_FILE,
    Candidate,
    CandidateEvent,
    MissedMark,
    ReviewSession,
    ScanSettings,
    Verdict,
    VideoMeta,
    bin_scores,
    carry_over,
    load_scores,
    review_dir_for,
    save_scores,
)
from finals_clipper.web import start_server

ELIM = EventType.ELIMINATION
SEGMENT_BYTES = bytes(range(256)) * 40  # 10 KiB of predictable data


# --- store --------------------------------------------------------------------------------


def make_session(video: Path, candidates: int = 2) -> ReviewSession:
    roi = Roi(x=0.4, y=0.5, w=0.2, h=0.1)
    return ReviewSession(
        created_at=datetime(2026, 12, 11, 18, 0),
        video=VideoMeta(
            path=str(video), width=1280, height=720, duration_s=60, fps=30, codec="h264"
        ),
        settings=ScanSettings(
            event=ELIM,
            roi=roi,
            region_px=(512, 360, 768, 432),
            templates=["templates/elimination.png"],
            candidate_threshold=0.6,
            working_threshold=0.8,
            consecutive_frames=2,
            cooldown_s=1.2,
            fps=30,
            pre_roll_s=8,
            post_roll_s=4,
            max_extension_s=10,
        ),
        candidates=[
            Candidate(
                id=i,
                start_s=10.0 * i,
                end_s=10.0 * i + 8,
                events=[CandidateEvent(kind=ELIM, t=10.0 * i + 4, confidence=0.9)],
                peak_score=0.9,
                segment=f"{i:03d}.mp4",
            )
            for i in range(1, candidates + 1)
        ],
    )


def test_session_roundtrip_and_counts(tmp_path: Path) -> None:
    session = make_session(tmp_path / "match.mkv")
    session.candidates[0].verdict = Verdict.CONFIRMED
    session.candidates[0].kills = 2
    path = tmp_path / SESSION_FILE
    session.save(path)
    loaded = ReviewSession.load(path)
    assert loaded == session
    assert loaded.reviewed_count == 1
    loaded.candidates[1].kills = 0  # a count alone is an answer too
    assert loaded.reviewed_count == 2 and loaded.candidates[1].answered
    assert loaded.candidate(1).detected_count == 1
    with pytest.raises(KeyError):
        loaded.candidate(99)
    assert not path.with_name(SESSION_FILE + ".tmp").exists()


def cand(
    cid: int, times: list[float], verdict: Verdict | None = None, kills: int | None = None
) -> Candidate:
    return Candidate(
        id=cid,
        start_s=max(0.0, times[0] - 8),
        end_s=times[-1] + 4,
        events=[CandidateEvent(kind=ELIM, t=t, confidence=0.9) for t in times],
        peak_score=0.9,
        segment=f"{cid:03d}.mp4",
        verdict=verdict,
        kills=kills,
    )


def sessions(old: list[Candidate], new: list[Candidate]) -> tuple[ReviewSession, ReviewSession]:
    before = make_session(Path("match.mkv"), candidates=0)
    before.candidates = old
    before.missed = [MissedMark(t=100.0)]
    after = make_session(Path("match.mkv"), candidates=0)
    after.settings.cooldown_s = 4.0
    after.candidates = new
    return before, after


def test_carry_over_answers_to_a_rescan() -> None:
    old, new = sessions(
        [
            cand(1, [10.0, 11.3, 12.6], Verdict.REJECTED, kills=1),  # one popup counted 3 times
            cand(2, [30.0], Verdict.REJECTED),
            cand(3, [50.0], Verdict.SPECTATING),
            cand(4, [70.0], Verdict.CONFIRMED),  # the rescan no longer finds it
            cand(5, [90.0]),  # never answered
        ],
        [cand(1, [10.0]), cand(2, [30.0]), cand(3, [50.0]), cand(4, [90.0]), cand(5, [110.0])],
    )
    result = carry_over(old, new)
    assert (result.carried, result.fresh, result.lost) == ([1, 2, 3], [4, 5], [4])
    answers = [(c.verdict, c.kills) for c in new.candidates]
    assert answers == [
        (Verdict.CONFIRMED, None),  # 1 real == 1 found
        (Verdict.REJECTED, 0),
        (Verdict.SPECTATING, None),
        (None, None),
        (None, None),
    ]
    assert [m.t for m in new.missed] == [100.0]


def test_carry_over_merges_but_never_splits() -> None:
    old, new = sessions(
        [cand(1, [10.0], Verdict.CONFIRMED), cand(2, [13.0], Verdict.REJECTED, kills=1)],
        [cand(1, [10.0, 13.0])],
    )
    assert carry_over(old, new).carried == [1]
    assert (new.candidates[0].verdict, new.candidates[0].kills) == (Verdict.CONFIRMED, None)

    old, new = sessions(
        [cand(1, [10.0, 16.0], Verdict.REJECTED, kills=2)],
        [cand(1, [10.0]), cand(2, [16.0])],  # each half alone: the count can't be split
    )
    result = carry_over(old, new)
    assert (result.carried, result.fresh, result.lost) == ([], [1, 2], [1])


def test_review_dir_and_scores(tmp_path: Path) -> None:
    video = Path("D:/rec/match 1.mkv")
    assert review_dir_for(video) == Path("D:/rec/match 1.elimination.review")
    assert review_dir_for(video, EventType.ASSIST) == Path("D:/rec/match 1.assist.review")
    scores = np.array([0.1, 0.9, 0.2, 0.3, 0.8, 0.1], dtype=np.float32)
    save_scores(tmp_path / SCORES_FILE, scores)
    assert np.array_equal(load_scores(tmp_path / SCORES_FILE), scores)
    assert bin_scores(scores, 3) == pytest.approx([0.9, 0.3, 0.8])
    assert len(bin_scores(scores, 100)) == 6
    assert bin_scores(np.array([], dtype=np.float32), 5) == []


def test_find_events_on_a_score_track() -> None:
    from finals_clipper.engine import EventRule

    track = np.zeros(300, dtype=np.float32)
    track[90:120] = 0.9  # 3.0 s .. 4.0 s
    track[150] = 0.95  # one-frame spike: ignored
    events = find_events(track, 30.0, EventRule(0.6, 2, 1.2), ELIM, datetime(2026, 1, 1))
    assert len(events) == 1
    assert events[0].at.mono == pytest.approx(3.0)
    assert events[0].confidence == pytest.approx(0.9)


def test_find_events_reports_the_popup_peak_not_its_fade_in() -> None:
    from finals_clipper.engine import EventRule

    track = np.zeros(600, dtype=np.float32)
    track[90:96] = 0.65  # fade-in: the engine confirms here
    track[96:180] = 0.98
    track[300:400] = 0.7  # a second, weak popup: its peak must not borrow the first one's
    events = find_events(track, 30.0, EventRule(0.6, 2, 4.0), ELIM, datetime(2026, 1, 1))
    assert [round(e.confidence, 2) for e in events] == [0.98, 0.7]


# --- server -------------------------------------------------------------------------------


def test_parse_range() -> None:
    assert parse_range(None, 100) is None
    assert parse_range("bytes=0-", 100) == (0, 99)
    assert parse_range("bytes=10-19", 100) == (10, 19)
    assert parse_range("bytes=90-500", 100) == (90, 99)
    assert parse_range("bytes=-10", 100) == (90, 99)
    for bad in ("bytes=100-", "bytes=20-10", "bytes=-0", "bytes=-", "items=0-1"):
        with pytest.raises(ValueError):
            parse_range(bad, 100)


FAR_FUTURE = 4e9  # a clock long after every test file was written: nothing is "recording"


def fake_probe(path: Path, **_: object) -> VideoInfo:
    return VideoInfo(width=1280, height=720, duration_s=60.0, fps=30.0, codec="h264")


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    folder = tmp_path / "video"
    folder.mkdir()
    video = folder / "match.mkv"
    video.write_bytes(SEGMENT_BYTES)
    (folder / "notes.txt").write_text("not a recording")
    (tmp_path / "secret.mkv").write_bytes(b"outside the recordings folder")
    review_dir = review_dir_for(video, ELIM)
    review_dir.mkdir()
    make_session(video).save(review_dir / SESSION_FILE)
    save_scores(review_dir / SCORES_FILE, np.linspace(0, 1, 1800, dtype=np.float32))

    config = AppConfig.model_validate(
        {
            "clip": {"output_dir": str(tmp_path / "clips")},
            "capture": {"roi": {"elimination": {"x": 0.4, "y": 0.5, "w": 0.2, "h": 0.1}}},
            "detection": {"elimination": {"templates": ["t.png"], "threshold": 0.8}},
        }
    )
    library = Library([folder], lambda: config, prober=fake_probe, clock=lambda: FAR_FUTURE)
    srv = start_server(LibraryApp(library))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv.server_address[1], review_dir
    srv.shutdown()
    srv.server_close()


R = "r=0/match.mkv"
JSON = {"Content-Type": "application/json"}


def call(
    port: int,
    method: str,
    path: str,
    body: object | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    if body is None and method in ("POST", "DELETE"):
        body = {}
    data = json.dumps(body).encode() if body is not None else None
    sent = ({**JSON} if data is not None else {}) | (headers or {})
    conn.request(method, path, body=data, headers=sent)
    resp = conn.getresponse()
    result = resp.status, dict(resp.getheaders()), resp.read()
    conn.close()
    return result


def call_json(port: int, method: str, path: str, body: object | None = None) -> Any:
    status, _, payload = call(port, method, path, body)
    assert status == 200, payload
    return json.loads(payload)


def test_pages_and_library(server: tuple[int, Path]) -> None:
    port, _ = server
    for path in ("/", "/records", "/rec?" + R, "/clips"):
        status, headers, page = call(port, "GET", path)
        assert status == 200 and headers["Content-Type"].startswith("text/html")
        assert b"Finals Clipper" in page and b'src="/nav.js"' in page
    assert call(port, "GET", "/")[2] == call(port, "GET", "/records")[2]  # no status part here
    status, headers, script = call(port, "GET", "/nav.js")
    assert status == 200 and headers["Content-Type"].startswith("text/javascript")
    assert b"/records" in script and b"/logo.svg" in script and b"/about" in script
    status, _, welcome = call(port, "GET", "/welcome")
    assert status == 200 and "Настроить OBS".encode() in welcome
    status, _, about = call(port, "GET", "/about")
    assert status == 200 and b"Easy Anti-Cheat" in about
    status, headers, sheet = call(port, "GET", "/theme.css")
    assert status == 200 and headers["Content-Type"].startswith("text/css")
    assert b"--accent" in sheet and b"googleapis" not in sheet  # nothing from the web
    for path in ("/logo.svg", "/favicon.svg"):
        status, headers, logo = call(port, "GET", path)
        assert status == 200 and headers["Content-Type"] == "image/svg+xml"
        assert logo.startswith(b"<svg")
    for path in ("/api/status", "/api/obs.jpg", "/api/preview.jpg", "/clips/a.mp4"):
        assert call(port, "GET", path)[0] == 404
    library = call_json(port, "GET", "/api/library")
    [entry] = library["recordings"]  # notes.txt is not a recording
    assert entry["key"] == "0/match.mkv" and entry["duration_s"] == 60.0
    assert entry["kinds"]["elimination"]["candidates"] == 2
    assert not entry["writing"] and not entry["cut_off"]


def test_recording_payload(server: tuple[int, Path]) -> None:
    port, _ = server
    rec = call_json(port, "GET", "/api/rec?" + R)
    assert rec["name"] == "match.mkv"
    session = rec["sessions"]["elimination"]
    assert session["video"]["name"] == "match.mkv" and len(session["candidates"]) == 2
    assert call(port, "GET", "/api/rec?r=0/other.mkv")[0] == 404
    assert call(port, "GET", "/api/rec")[0] == 400


def test_recording_clips_are_listed_served_and_cut(server: tuple[int, Path]) -> None:
    port, review_dir = server
    root = review_dir.parent.parent
    assert call_json(port, "GET", "/api/rec?" + R)["clips"] == []
    status, _, body = call(port, "POST", "/api/clips?" + R)
    assert status == 409 and b"not reviewed" in body  # two moments have no answer yet

    clip = root / "clips" / "2026-12-11" / "18-00-14_elim-x1.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"clip bytes")
    ClipSidecar(
        clip=clip.name, created_at=datetime(2026, 12, 11, 19),
        recorded_at=datetime(2026, 12, 11, 18),
        score=10, counts={ELIM: 1}, source=str(review_dir.parent / "match.mkv"),
        source_start_s=6, source_end_s=18, planned_start_s=6, events=[],
    ).save(clip.with_suffix(".json"))  # fmt: skip
    [listed] = call_json(port, "GET", "/api/rec?" + R)["clips"]
    assert listed["file"] == "2026-12-11/18-00-14_elim-x1.mp4" and listed["score"] == 10
    [entry] = call_json(port, "GET", "/api/cliplist")["clips"]
    assert entry["keys"] is False  # no keys were noted for it
    status, headers, body = call(port, "GET", f"/clip?{R}&c={listed['file']}")
    assert status == 200 and body == b"clip bytes" and headers["Content-Type"] == "video/mp4"
    for c in ("2026-12-11/18-00-14_elim-x1.json", "../video/match.mkv", "nope.mp4"):
        assert call(port, "GET", f"/clip?{R}&c={c}")[0] == 404, c
    assert call(port, "GET", "/clip?" + R)[0] == 400

    for cid in (1, 2):
        call_json(
            port, "POST", f"/api/candidate?{R}&kind=elimination&id={cid}", {"verdict": "rejected"}
        )
    job = call_json(port, "POST", "/api/clips?" + R)
    assert job["action"] == "clips" and job["state"] in ("queued", "running", "done", "error")


def test_scores_whole_video_and_range(server: tuple[int, Path]) -> None:
    port, _ = server
    whole = call_json(port, "GET", f"/api/scores?{R}&kind=elimination&bins=100")
    assert len(whole["bins"]) == 100
    assert whole["bin_s"] == pytest.approx(0.6)
    assert whole["candidate_threshold"] == 0.6
    part = call_json(port, "GET", f"/api/scores?{R}&kind=elimination&start=10&end=20&bins=10")
    assert part["start_s"] == pytest.approx(10.0)
    assert len(part["bins"]) == 10
    assert call(port, "GET", f"/api/scores?{R}&kind=elimination&start=abc")[0] == 400
    assert call(port, "GET", f"/api/scores?{R}&kind=assist")[0] == 404  # not scanned
    assert call(port, "GET", f"/api/scores?{R}&kind=nonsense")[0] == 400


def test_verdicts_are_saved_to_disk(server: tuple[int, Path]) -> None:
    port, review_dir = server
    url = f"/api/candidate?{R}&kind=elimination&id="
    saved = call_json(port, "POST", url + "1", {"verdict": "spectating"})
    assert saved["verdict"] == "spectating"
    call_json(port, "POST", url + "1", {"kills": 3})
    on_disk = ReviewSession.load(review_dir / SESSION_FILE).candidate(1)
    assert (on_disk.verdict, on_disk.kills) == (Verdict.SPECTATING, 3)

    call_json(port, "POST", url + "1", {"verdict": None, "kills": None})
    assert ReviewSession.load(review_dir / SESSION_FILE).candidate(1).verdict is None

    assert call(port, "POST", url + "1", {"verdict": "maybe"})[0] == 400
    assert call(port, "POST", url + "1", {"kills": -1})[0] == 400
    assert call(port, "POST", url + "42", {"verdict": "confirmed"})[0] == 404
    assert call(port, "POST", url + "x", {"verdict": "confirmed"})[0] == 400


def test_missed_mark_takes_the_session_event_kind(tmp_path: Path) -> None:
    session = make_session(tmp_path / "match.mkv")
    session.settings.event = EventType.ASSIST
    session.save(tmp_path / SESSION_FILE)
    app = ReviewApp(tmp_path)
    assert app.add_missed({"t": 5.0})[0]["kind"] == "assist"
    assert [m["kind"] for m in app.add_missed({"t": 6.0, "kind": "elimination"})] == [
        "assist",
        "elimination",
    ]


def test_missed_marks(server: tuple[int, Path]) -> None:
    port, review_dir = server
    url = f"/api/missed?{R}&kind=elimination"
    call_json(port, "POST", url, {"t": 30.5})
    marks = call_json(port, "POST", url, {"t": 12.0})
    assert [m["t"] for m in marks] == [12.0, 30.5]
    assert call(port, "POST", url, {"t": 999})[0] == 400  # past the end
    assert call(port, "POST", url, {})[0] == 400
    marks = call_json(port, "DELETE", url + "&i=0")
    assert [m["t"] for m in marks] == [30.5]
    assert call(port, "DELETE", url + "&i=5")[0] == 404
    assert len(ReviewSession.load(review_dir / SESSION_FILE).missed) == 1


def test_recording_is_served_with_ranges(server: tuple[int, Path]) -> None:
    port, _ = server
    status, headers, body = call(port, "GET", "/video?" + R)
    assert status == 200 and body == SEGMENT_BYTES
    assert headers["Accept-Ranges"] == "bytes" and headers["Content-Type"] == "video/x-matroska"
    status, headers, body = call(port, "GET", "/video?" + R, headers={"Range": "bytes=100-199"})
    assert status == 206 and body == SEGMENT_BYTES[100:200]
    assert headers["Content-Range"] == f"bytes 100-199/{len(SEGMENT_BYTES)}"
    status, headers, _ = call(port, "GET", "/video?" + R, headers={"Range": "bytes=99999-"})
    assert status == 416


def test_only_listed_recordings_are_served(server: tuple[int, Path]) -> None:
    port, _ = server
    for key in (
        "0/notes.txt",
        "0/../secret.mkv",
        "0/..%2Fsecret.mkv",
        "1/match.mkv",
        "x/match.mkv",
    ):
        assert call(port, "GET", f"/video?r={key}")[0] == 404, key
    assert call(port, "GET", "/nope")[0] == 404


def test_preview_frames(tmp_path: Path) -> None:
    folder = tmp_path / "video"
    folder.mkdir()
    (folder / "match.mkv").write_bytes(b"x")
    (folder / "bad.mkv").write_bytes(b"y")

    def thumbnailer(path: Path, at: float, dest: Path) -> None:
        if path.name == "bad.mkv":
            raise MediaError("unreadable")
        dest.write_bytes(b"\xff\xd8preview")

    config = AppConfig.model_validate({"clip": {"output_dir": str(tmp_path / "clips")}})
    library = Library(
        [folder],
        lambda: config,
        prober=fake_probe,
        clock=lambda: FAR_FUTURE,
        cache_dir=tmp_path / "cache",
        thumbnailer=thumbnailer,
    )
    srv = start_server(LibraryApp(library))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        status, headers, body = call(port, "GET", "/thumb?r=0/match.mkv")
        assert status == 200 and body == b"\xff\xd8preview"
        assert headers["Content-Type"] == "image/jpeg"
        assert call(port, "GET", "/thumb?r=0/bad.mkv")[0] == 404
        assert call(port, "GET", "/thumb?r=0/none.mkv")[0] == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_foreign_host_header_is_rejected(server: tuple[int, Path]) -> None:
    port, _ = server
    status, _, _ = call(port, "GET", "/api/library", headers={"Host": "evil.example:80"})
    assert status == 403


def test_changes_need_json_from_our_own_origin(server: tuple[int, Path]) -> None:
    port, _ = server
    url = f"/api/missed?{R}&kind=elimination"
    form = {"Content-Type": "text/plain"}  # what a cross-site form can send without preflight
    assert call(port, "POST", url, {"t": 1.0}, headers=form)[0] == 403
    evil = {"Origin": "http://evil.example"}
    assert call(port, "POST", url, {"t": 1.0}, headers=evil)[0] == 403
    ours = {"Origin": f"http://127.0.0.1:{port}"}
    assert call(port, "POST", url, {"t": 1.0}, headers=ours)[0] == 200


def test_clip_list_and_files(server: tuple[int, Path]) -> None:
    port, review_dir = server
    listing = call_json(port, "GET", "/api/cliplist")
    assert listing["clips"] == [] and listing["total_size"] == 0  # no clip folder yet
    secret = review_dir.parent.parent / "secret.mkv"
    for name in ("x.mp4", "../secret.mkv", str(secret), "../video/match.mkv"):
        assert call(port, "GET", f"/clipfile?c={quote(name)}")[0] == 404
    assert call(port, "GET", "/clipfile")[0] == 400
    assert call(port, "DELETE", "/api/clip?c=x.mp4")[0] == 404
    assert call(port, "DELETE", "/api/rec?r=0/none.mkv")[0] == 404
    assert call(port, "DELETE", "/api/rec?r=9/x.mkv")[0] == 404


def test_bad_json_body(server: tuple[int, Path]) -> None:
    port, _ = server
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(
        "POST",
        f"/api/missed?{R}&kind=elimination",
        body=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert conn.getresponse().status == 400
    conn.close()


# --- end to end on a synthetic recording -------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg not on PATH"
)

POPUP_AT = (520, 380)  # where the popup is drawn in the 1280x720 test video
POPUP_TIMES = [(3.0, 4.5), (20.0, 21.5), (24.0, 25.0)]  # the last two merge into one clip


def make_popup() -> np.ndarray:
    img = np.full((70, 240, 3), 20, dtype=np.uint8)
    cv2.rectangle(img, (3, 3), (236, 66), (0, 200, 255), 3)
    cv2.putText(img, "ELIMINATED", (14, 47), cv2.FONT_HERSHEY_DUPLEX, 1.0, (255, 255, 255), 2)
    return img


@pytest.fixture(scope="module")
def synthetic_video(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("synthetic")
    popup_png = root / "popup.png"
    cv2.imencode(".png", make_popup())[1].tofile(popup_png)
    template = root / "template.png"
    cv2.imencode(".png", make_popup()[10:60, 10:230])[1].tofile(template)

    enable = "+".join(f"between(t,{a},{b})" for a, b in POPUP_TIMES)
    video = root / "match.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30:duration=32",
            "-i",
            str(popup_png),
            "-filter_complex",
            f"[0][1]overlay={POPUP_AT[0]}:{POPUP_AT[1]}:enable='{enable}'",
            "-c:v",
            h264(),
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ],
        check=True,
    )
    return video, template


@needs_ffmpeg
def test_odd_roi_frames_match_the_decoded_frame(synthetic_video: tuple[Path, Path]) -> None:
    # Regression: ffmpeg rounds an odd crop of 4:2:0 video, which sheared every frame read.
    video, _ = synthetic_video
    region = PixelRegion(517, 377, 768, 453)  # odd left/top/width/height, popup inside
    at = 4.0
    frame = next(f for t, f in read_roi_frames(video, region, fps=30) if t >= at)
    full = cv2.cvtColor(extract_frame(video, at), cv2.COLOR_BGR2GRAY)
    expected = full[region.top : region.bottom, region.left : region.right]
    assert frame.shape == expected.shape == (76, 251)
    assert np.abs(frame.astype(int) - expected.astype(int)).mean() < 3


@needs_ffmpeg
def test_scan_finds_popups(synthetic_video: tuple[Path, Path]) -> None:
    video, template = synthetic_video
    review_dir = review_dir_for(video)
    options = ScanOptions(
        event=ELIM,
        roi=Roi(x=0.35, y=0.45, w=0.3, h=0.2),  # 448..832 x 324..468 px, popup inside
        templates=(template,),
        candidate_threshold=0.6,
        working_threshold=0.8,
        consecutive_frames=2,
        cooldown_s=1.2,
        max_extension_s=10,
        pre_roll_s=2,
        post_roll_s=2,
    )
    stages: list[str] = []
    session = scan_video(video, review_dir, options, progress=lambda s, d, t: stages.append(s))

    assert [len(c.events) for c in session.candidates] == [1, 2]
    times = [e.t for c in session.candidates for e in c.events]
    assert times == pytest.approx([a for a, _ in POPUP_TIMES], abs=0.1)
    first = session.candidates[0]
    assert (first.start_s, first.end_s) == pytest.approx((1.0, 5.0), abs=0.1)
    assert first.peak_score > 0.9
    assert "scan" in set(stages)
    scores = load_scores(review_dir / SCORES_FILE)
    assert scores.size == pytest.approx(32 * 30, abs=2)
    assert float(scores[:60].max()) < 0.5  # before the first popup: background only
    assert ReviewSession.load(review_dir / SESSION_FILE) == session


def test_renaming_a_recording_over_http(server: tuple[int, Path]) -> None:
    port, review_dir = server
    status, _, body = call(port, "POST", "/api/rec/rename?" + R, {"name": "a:b"})
    assert status == 409 and "нельзя" in json.loads(body)["error"]
    assert call(port, "POST", "/api/rec/rename?" + R, {"nope": 1})[0] == 400
    done = call_json(port, "POST", "/api/rec/rename?" + R, {"name": "Финал"})
    assert done == {"key": "0/Финал.mkv", "name": "Финал.mkv"}
    assert not review_dir.exists() and (review_dir.parent / "Финал.elimination.review").is_dir()
    from urllib.parse import quote

    rec = call_json(port, "GET", "/api/rec?r=" + quote(done["key"]))
    assert rec["name"] == "Финал.mkv" and "elimination" in rec["sessions"]
    assert call(port, "POST", "/api/clip/rename?c=x.mp4", {"name": "y"})[0] == 404
    assert call(port, "POST", "/api/clip/share?c=x.mp4&do=copy", {})[0] == 404
    assert call(port, "POST", "/api/clip/share?c=x.mp4", {})[0] == 400  # no action
    assert call(port, "POST", "/api/reveal", {"path": "C:/Windows/notepad.exe"})[0] == 404


def test_the_discord_copy_takes_the_clip_keys_when_asked(
    server: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from finals_clipper import share

    port, review_dir = server
    clip = review_dir.parent.parent / "clips" / "2026-12-11" / "18-00-14_elim-x1.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"clip bytes")
    ClipSidecar(
        clip=clip.name, created_at=datetime(2026, 12, 11, 19),
        recorded_at=datetime(2026, 12, 11, 18),
        score=10, counts={ELIM: 1}, source="match.mkv",
        source_start_s=6, source_end_s=18, planned_start_s=6, events=[],
        inputs=[(0.0, "W", True), (1.5, "W", False)],
    ).save(clip.with_suffix(".json"))  # fmt: skip
    [entry] = call_json(port, "GET", "/api/cliplist")["clips"]
    assert entry["keys"] is True
    asked: list[share.Keys | None] = []

    def for_discord(src: Path, folder: Path, *, keys: share.Keys | None = None) -> Path:
        asked.append(keys)
        return src

    monkeypatch.setattr(share, "for_discord", for_discord)
    monkeypatch.setattr(share, "copy_file", lambda path, caption="": None)
    q = "/api/clip/share?c=2026-12-11/18-00-14_elim-x1.mp4&do=discord"
    call_json(port, "POST", q, {})
    call_json(port, "POST", q + "&keys=1", {})
    assert asked[0] is None
    assert asked[1] == share.Keys([(0.0, "W", True), (1.5, "W", False)], "middle-left")

    # The player draws the same overlay over the clip.
    keys = call_json(port, "GET", "/api/clip/keys?c=2026-12-11/18-00-14_elim-x1.mp4")
    assert keys["changes"] == [[0.0, "W", True], [1.5, "W", False]]
    assert keys["position"] == "middle-left"
    names = {b["name"] for b in keys["drawing"]["boxes"]}
    assert {"W", "Shift", "LMB", "RMB"} <= names and keys["drawing"]["height_share"] == 0.18
    assert call(port, "GET", "/api/clip/keys?c=../x.mp4")[0] == 404


def test_several_clips_go_on_the_clipboard_together(
    server: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from finals_clipper import share

    port, review_dir = server
    day = review_dir.parent.parent / "clips" / "2026-12-11"
    day.mkdir(parents=True)
    for name in ("18-00-14_elim-x1.mp4", "18-05-00_elim-x2.mp4"):
        (day / name).write_bytes(b"clip bytes")
        ClipSidecar(
            clip=name, created_at=datetime(2026, 12, 11, 19),
            recorded_at=datetime(2026, 12, 11, 18),
            score=10, counts={ELIM: 1}, source="match.mkv",
            source_start_s=6, source_end_s=18, planned_start_s=6, events=[],
        ).save((day / name).with_suffix(".json"))  # fmt: skip
    made = day.parent / share.DISCORD_FOLDER / "18-00-14_elim-x1.mp4"
    made.parent.mkdir()
    made.write_bytes(b"small")
    copied: list[list[Path]] = []
    monkeypatch.setattr(share, "copy_files", lambda paths, caption="": copied.append(list(paths)))
    monkeypatch.setattr(share, "copy_file", lambda path, caption="": copied.append([path]))
    monkeypatch.setattr(share, "for_discord", lambda src, folder, *, keys=None: made)

    files = ["2026-12-11/18-00-14_elim-x1.mp4", "2026-12-11/18-05-00_elim-x2.mp4"]
    done = call_json(port, "POST", "/api/clips/copy", {"files": files})
    assert done == {"copied": 2, "size": 20}
    assert [p.name for p in copied[-1]] == ["18-00-14_elim-x1.mp4", "18-05-00_elim-x2.mp4"]

    # Discord copies made one by one stay off the clipboard, then go there together.
    q = "/api/clip/share?c=2026-12-11/18-00-14_elim-x1.mp4&do=discord&clip=0"
    one = call_json(port, "POST", q, {})
    assert one["copied"] is False and len(copied) == 1
    assert call_json(port, "POST", "/api/clips/copy", {"made": [one["path"]]})["copied"] == 1
    assert copied[-1] == [made]

    assert call(port, "POST", "/api/clips/copy", {"files": ["../x.mp4"]})[0] == 404
    assert call(port, "POST", "/api/clips/copy", {"made": ["C:/Windows/notepad.exe"]})[0] == 404
    assert call(port, "POST", "/api/clips/copy", {"files": "x"})[0] == 400
    assert call(port, "POST", "/api/clips/copy", {})[0] == 400
