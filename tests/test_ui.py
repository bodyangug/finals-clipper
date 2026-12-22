from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import cv2
import numpy as np
from test_clip_files import write_clip
from test_score_row import YELLOW, row_template, scene

from finals_clipper.capture import crop_region
from finals_clipper.config import load_config
from finals_clipper.detectors.score_row import ScoreRow
from finals_clipper.events import EventType, GameEvent
from finals_clipper.game import GameState
from finals_clipper.ui.clips import ClipLibrary
from finals_clipper.ui.live import LiveDetector
from finals_clipper.ui.server import StatusApp
from finals_clipper.ui.status import Level, check_clips, check_config, recent_clips
from finals_clipper.web import start_server

if TYPE_CHECKING:
    from finals_clipper.session import SessionRunner

ELIM = EventType.ELIMINATION
POPUP_AT = (520, 300)  # top-left of the popup in a 1280x720 frame


def make_popup(word: str) -> np.ndarray:
    img = np.full((70, 240, 3), 20, dtype=np.uint8)
    cv2.rectangle(img, (3, 3), (236, 66), (0, 200, 255), 3)
    cv2.putText(img, word, (14, 47), cv2.FONT_HERSHEY_DUPLEX, 1.0, (255, 255, 255), 2)
    return img


def no_game(names: Sequence[str]) -> GameState:
    return GameState(" / ".join(names), (), None, foreground=False, foreground_process=None)


def write_config(root: Path, *, template: bool = True, resolution: str = "[1280, 720]") -> Path:
    (root / "templates").mkdir(exist_ok=True)
    if template:
        popup = make_popup("ELIMINATED")[10:60, 10:230]
        cv2.imencode(".png", popup)[1].tofile(root / "templates" / "elim.png")
    path = root / "config.toml"
    path.write_text(
        f"""
[capture]
template_resolution = {resolution}

[capture.roi.elimination]
x = 0.38
y = 0.38
w = 0.24
h = 0.16

[detection.elimination]
templates = ["templates/elim.png"]
threshold = 0.8
uncertain_low = 0.6
cooldown_s = 1.0

[clip]
output_dir = "clips"
""",
        encoding="utf-8",
    )
    return path


def frame(popup: bool) -> np.ndarray:
    img = np.full((720, 1280, 3), 60, dtype=np.uint8)
    cv2.circle(img, (200, 200), 80, (40, 120, 200), -1)  # some texture
    if popup:
        x, y = POPUP_AT
        img[y : y + 70, x : x + 240] = make_popup("ELIMINATED")
    return img


# --- checks --------------------------------------------------------------------------------


def test_check_config(tmp_path: Path) -> None:
    config, check = check_config(write_config(tmp_path))
    assert config is not None
    assert check.level is Level.OK
    assert ("шаблоны сняты под", "1280×720") in check.details

    (tmp_path / "templates" / "elim.png").unlink()
    _, check = check_config(tmp_path / "config.toml")
    assert check.level is Level.ERROR

    (tmp_path / "config.toml").write_text("not toml [")
    config, check = check_config(tmp_path / "config.toml")
    assert config is None and check.level is Level.ERROR


def test_the_recording_card_follows_the_capture(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    game = [no_game(["Discovery.exe"])]
    said: list[str | None] = [None]
    on = [False]
    capture = SimpleNamespace(
        folder=tmp_path / ".buffer",
        recording=False,
        alive=lambda: on[0],
        problem=lambda: said[0],
    )

    def card(session: object) -> tuple[str, str]:
        app = StatusApp(
            path, locate=lambda names: game[0], session=cast("SessionRunner | None", session)
        )
        check = app._check_recording()
        assert ("звук", "только игра") in check.details
        return check.level.value, check.summary

    session = SimpleNamespace(recorder=capture)
    assert card(None) == ("off", "сессия выключена")
    assert card(session) == ("off", "ждёт игру")
    on[0] = True
    assert card(session) == ("ok", "окно игры, ждёт матч")
    capture.recording = True
    assert card(session) == ("ok", "окно игры, буфер идёт (матч)")
    on[0] = False
    game[0] = GameState("Discovery.exe", (42,), None, foreground=False, foreground_process=None)
    said[0] = "No capable devices found"  # not an NVIDIA card, say
    assert card(session) == ("warn", "No capable devices found")


def test_check_clips_lists_newest_first(tmp_path: Path) -> None:
    out = tmp_path / "clips"
    check, clips = check_clips(out)
    assert check.level is Level.OK and clips == []
    write_clip(out / "2026-12-11", "a", 30, datetime(2026, 12, 11, 16, 0))
    write_clip(out / "2026-12-12", "b", 4, datetime(2026, 12, 12, 16, 0))
    assert [c.path for c in recent_clips(out)] == ["2026-12-12/b.mp4", "2026-12-11/a.mp4"]
    check, _ = check_clips(out)
    assert "2 клипа," in check.summary


# --- live detector -------------------------------------------------------------------------


class ListSource:
    description = "тестовые кадры"

    def __init__(self, frames: list[tuple[float, np.ndarray]]) -> None:
        self._frames = frames

    def frames(self):  # type: ignore[no-untyped-def]
        for t, f in self._frames:
            yield t, f, None

    def crop_to(self, box: object) -> None:
        pass


def popup_frames() -> list[tuple[float, np.ndarray]]:
    # 10 fps for 4 s, popup visible from 1.0 to 2.5 s.
    return [(i / 10, frame(1.0 <= i / 10 <= 2.5)) for i in range(40)]


def test_live_detector_finds_the_popup_and_renders_previews(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    live = LiveDetector(config, ListSource([]), preview_every_s=0.0)
    events = [e for t, f in popup_frames() for e in live.process(t, f)]
    assert [(e.kind.value, round(e.t_s, 1)) for e in events] == [("elimination", 1.0)]

    snap = live.snapshot()
    assert snap["frame_size"] == [1280, 720]
    [track] = snap["tracks"]
    assert track["error"] is None
    assert max(s for _, s in track["history"]) > 0.95
    assert snap["events"][0]["kind"] == "elimination"
    assert (live.preview_jpeg() or b"")[:2] == b"\xff\xd8"  # a JPEG
    assert (live.crop_jpeg(next(iter(config.detection))) or b"")[:2] == b"\xff\xd8"


def test_live_detector_does_not_count_popups_while_dead(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    live = LiveDetector(config, ListSource([]), preview_every_s=0.0)

    def dead_frame(popup: bool) -> np.ndarray:
        img = frame(popup)
        img[670:, :] = (75, 49, 207)  # the red "RESPAWN AVAILABLE IN" bar, top edge at 0.931
        return img

    # Own kill at 1.0 s; died at 1.8 s with its popup still up; a teammate's kill at 5.0 s.
    popup = [10 <= i <= 25 or 50 <= i <= 65 for i in range(80)]
    frames = [(i / 10, frame(popup[i]) if i < 18 else dead_frame(popup[i])) for i in range(80)]
    events = [e for t, f in frames for e in live.process(t, f)]
    assert [(round(e.t_s, 1), e.counted) for e in events] == [(1.0, True), (5.0, False)]

    snap = live.snapshot()
    assert snap["dead"] is True
    assert [e["counted"] for e in snap["events"]] == [False, True]  # newest first
    app = StatusApp(tmp_path / "config.toml", live, locate=no_game)
    detector = {c["key"]: c for c in app.status_payload()["checks"]}["detector"]
    assert ["игрок", "мёртв: новые события не засчитываются"] in detector["details"]
    assert ["событий", "1 (ещё 1 не ваших)"] in detector["details"]


def test_an_own_assist_after_death_is_kept_by_its_score_row(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    row = ScoreRow({ELIM: row_template("ELIMINATION")}, 0.65, (2560, 1440))
    live = LiveDetector(config, ListSource([]), preview_every_s=0.0, score_row=row)
    own: list[GameEvent] = []
    live.add_listener(own.append)

    def dead_frame(popup: bool, scored: bool) -> np.ndarray:
        img = frame(popup)
        img[670:, :] = (75, 49, 207)  # dead the whole time
        if scored:  # the yellow "ELIMINATION | +250" under the popup: the player's own
            img[290:376, 490:790] = scene(720, "ELIMINATION", YELLOW)[:, :300]
        return img

    # Popups at 1.0 s (with the row after it) and 4.0 s (without: a teammate's).
    frames = [
        (i / 10, dead_frame(10 <= i <= 12 or 40 <= i <= 42, 14 <= i <= 19)) for i in range(70)
    ]
    decided = [(round(e.t_s, 1), e.counted) for t, f in frames for e in live.process(t, f)]
    assert decided == [(1.0, True), (4.0, False)]
    assert [(e.kind, round(e.at.mono, 1)) for e in own] == [(ELIM, 1.0)]


class BandSource:
    """Crops like the screen source: from the frame after `crop_to`, only the band asked for."""

    description = "полоса"

    def __init__(self, frames: list[tuple[float, np.ndarray]]) -> None:
        self._frames = frames
        self.box: tuple[float, float, float, float] | None = None
        self.asked: list[tuple[float, float, float, float] | None] = []

    def crop_to(self, box: tuple[float, float, float, float] | None) -> None:
        self.box = box
        self.asked.append(box)

    def frames(self):  # type: ignore[no-untyped-def]
        for t, f in self._frames:
            if self.box is None:
                yield t, f, None
                continue
            h, w = f.shape[:2]
            region, placement = crop_region((0, 0, w, h), self.box)
            yield t, f[region[1] : region[3], region[0] : region[2]], placement


def test_while_nobody_watches_only_the_band_the_detectors_read_is_captured(
    tmp_path: Path,
) -> None:
    config = load_config(write_config(tmp_path))
    row = ScoreRow({ELIM: row_template("ELIMINATION")}, 0.65, (2560, 1440))

    def dead_frame(popup: bool, scored: bool) -> np.ndarray:
        img = frame(popup)
        img[670:, :] = (75, 49, 207)
        if scored:
            img[290:376, 490:790] = scene(720, "ELIMINATION", YELLOW)[:, :300]
        return img

    # As in the test above: the own popup at 1.0 s and a teammate's at 4.0 s, both while dead.
    frames = [
        (i / 10, dead_frame(10 <= i <= 12 or 40 <= i <= 42, 14 <= i <= 19)) for i in range(70)
    ]
    source = BandSource(frames)
    live = LiveDetector(config, source, preview_every_s=0.0, score_row=row)
    live.start()
    live.join(10)
    snap = live.snapshot()
    assert [(e["t"], e["counted"]) for e in snap["events"]] == [(4.0, False), (1.0, True)]
    assert snap["cropped"] and snap["frame_size"] == [1280, 720]
    [band] = source.asked  # after the first frame, which showed the whole image
    assert band is not None and band[3] > 0.99 and 0.3 < band[1] < 0.4  # popups to death bar

    now = [0.0]
    watched = BandSource(frames[:3])
    live = LiveDetector(config, watched, preview_every_s=0.0, clock=lambda: now[0])
    assert live.preview_jpeg() is None  # the page asks for the preview: whole frames
    live.start()
    live.join(10)
    assert watched.asked == [] and not live.snapshot()["cropped"]
    assert (live.preview_jpeg() or b"")[:2] == b"\xff\xd8"


def test_live_detector_thread_runs_to_the_end(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    live = LiveDetector(config, ListSource(popup_frames()))
    live.start()
    live.join(10)
    snap = live.snapshot()
    assert snap["frames"] == 40 and snap["finished"] and not snap["running"]
    assert len(snap["events"]) == 1


def test_live_detector_rescales_templates_to_the_frame(tmp_path: Path) -> None:
    # Templates cut at 2560x1440, frames at 1280x720: the popup is half the template's size.
    config = load_config(write_config(tmp_path, resolution="[2560, 1440]"))
    live = LiveDetector(config, ListSource([]), preview_every_s=0.0)

    def small_popup_frame(popup: bool) -> np.ndarray:
        img = frame(False)
        if popup:
            half = cv2.resize(make_popup("ELIMINATED"), None, fx=0.5, fy=0.5)
            x, y = POPUP_AT
            img[y : y + half.shape[0], x : x + half.shape[1]] = half
        return img

    events = [e for i in range(40) for e in live.process(i / 10, small_popup_frame(10 <= i <= 25))]
    assert [(e.kind.value, round(e.t_s, 1)) for e in events] == [("elimination", 1.0)]

    checks = {
        c["key"]: c
        for c in StatusApp(tmp_path / "config.toml", live, locate=no_game).status_payload()[
            "checks"
        ]
    }
    assert list(checks) == ["game", "source", "detector", "recording", "session", "clips", "config"]
    assert checks["detector"]["level"] == "ok"  # a known scale is not a problem
    assert ["разрешение", "кадр 1280×720, шаблоны сняты под 2560×1440: масштаб ×0.5"] in checks[
        "detector"
    ]["details"]
    assert (checks["game"]["level"], checks["game"]["summary"]) == ("off", "игра не запущена")


# --- server --------------------------------------------------------------------------------


def get(port: int, path: str, host: str | None = None):  # type: ignore[no-untyped-def]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    res = conn.getresponse()
    return res.status, res.getheader("Content-Type"), res.read()


def test_server_serves_status_and_previews(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    live = LiveDetector(config, ListSource([]), preview_every_s=0.0)
    for t, f in popup_frames()[:15]:
        live.process(t, f)
    write_clip(tmp_path / "clips" / "2026-12-11", "16-20-10_elim-x1_s10", 10, datetime.now())
    app = StatusApp(tmp_path / "config.toml", live, locate=no_game)
    server = start_server(ClipLibrary(config), app)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, _, body = get(port, "/")
        assert status == 200 and b"Finals Clipper" in body and "Состояние".encode() in body
        assert get(port, "/api/capture.jpg")[0] == 404  # nothing is captured in tests
        status, _, body = get(port, "/api/status")
        data = json.loads(body)
        assert status == 200 and len(data["checks"]) == 7 and data["captured"] is False
        assert data["clips"][0]["path"] == "2026-12-11/16-20-10_elim-x1_s10.mp4"
        assert get(port, "/api/preview.jpg")[1] == "image/jpeg"
        assert get(port, "/api/roi/elimination.jpg")[0] == 200
        assert get(port, "/api/roi/nope.jpg")[0] == 404

        assert get(port, "/api/status", host="evil.example")[0] == 403
    finally:
        server.shutdown()
        server.server_close()
