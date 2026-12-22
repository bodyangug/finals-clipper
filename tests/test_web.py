"""The local web server: pages, the clips page's requests, and what it refuses."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from test_clip_files import write_clip
from test_ui import no_game, write_config

from finals_clipper import share
from finals_clipper.clip_files import ClipSidecar
from finals_clipper.config import load_config
from finals_clipper.encode import folder_lock
from finals_clipper.events import EventType
from finals_clipper.ui.clips import ApiError, ClipLibrary
from finals_clipper.ui.server import StatusApp
from finals_clipper.web import PAGES, parse_range, start_server

ELIM = EventType.ELIMINATION


def test_parse_range() -> None:
    assert parse_range(None, 100) is None
    assert parse_range("bytes=0-", 100) == (0, 99)
    assert parse_range("bytes=10-19", 100) == (10, 19)
    assert parse_range("bytes=90-500", 100) == (90, 99)
    assert parse_range("bytes=-10", 100) == (90, 99)
    for bad in ("bytes=100-", "bytes=20-10", "bytes=-0", "bytes=-", "items=0-1"):
        with pytest.raises(ValueError):
            parse_range(bad, 100)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[int, Path, StatusApp]]:
    """`(port, clip folder, status app)` of a running app with no clips yet."""
    config = write_config(tmp_path)
    (tmp_path / "secret.mkv").write_bytes(b"outside the clip folder")
    status = StatusApp(config, None, locate=no_game)
    srv = start_server(ClipLibrary(load_config(config)), status)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], tmp_path / "clips", status
    srv.shutdown()
    srv.server_close()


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


def test_pages_and_their_files(server: tuple[int, Path, StatusApp]) -> None:
    port, _, _ = server
    for path in PAGES:
        status, headers, page = call(port, "GET", path)
        assert status == 200 and headers["Content-Type"].startswith("text/html")
        assert b"Finals Clipper" in page and b'src="/nav.js"' in page
    status, headers, script = call(port, "GET", "/nav.js")
    assert status == 200 and headers["Content-Type"].startswith("text/javascript")
    assert all(f'"{path}"'.encode() in script for path in PAGES if path != "/welcome")
    status, headers, sheet = call(port, "GET", "/theme.css")
    assert status == 200 and headers["Content-Type"].startswith("text/css")
    assert b"--accent" in sheet and b"googleapis" not in sheet  # nothing from the web
    status, headers, logo = call(port, "GET", "/logo.svg")
    assert status == 200 and headers["Content-Type"] == "image/svg+xml"
    assert logo.startswith(b"<svg")
    for path in ("/api/capture.jpg", "/api/preview.jpg", "/api/roi/nope.jpg", "/nope"):
        assert call(port, "GET", path)[0] == 404


def test_only_clips_with_a_sidecar_are_served(server: tuple[int, Path, StatusApp]) -> None:
    port, clips, _ = server
    listing = call_json(port, "GET", "/api/cliplist")
    assert listing["clips"] == [] and listing["total_size"] == 0  # no clip folder yet
    clip = write_clip(clips / "2026-12-11", "16-20-10_elim-x1", 10, datetime(2026, 12, 11, 16))
    (clips / "stray.mp4").write_bytes(b"no sidecar")
    [entry] = call_json(port, "GET", "/api/cliplist")["clips"]
    assert entry["file"] == "2026-12-11/16-20-10_elim-x1.mp4" and entry["keys"] is False

    url = "/clipfile?c=" + quote(entry["file"])
    status, headers, body = call(port, "GET", url)
    assert (status, headers["Content-Type"], body) == (200, "video/mp4", clip.read_bytes())
    assert headers["Accept-Ranges"] == "bytes"
    status, headers, body = call(port, "GET", url, headers={"Range": "bytes=1-2"})
    assert (status, body, headers["Content-Range"]) == (206, b"li", "bytes 1-2/4")
    assert call(port, "GET", url, headers={"Range": "bytes=99-"})[0] == 416

    secret = clips.parent / "secret.mkv"
    for name in ("stray.mp4", "x.mp4", "../secret.mkv", str(secret), "../config.toml", ""):
        assert call(port, "GET", f"/clipfile?c={quote(name)}")[0] in (400, 404), name
    assert call(port, "GET", "/clipfile")[0] == 400


def test_clips_are_renamed_and_deleted_over_http(server: tuple[int, Path, StatusApp]) -> None:
    port, clips, _ = server
    clip = write_clip(clips, "one", 10, datetime(2026, 12, 11, 16))
    status, _, body = call(port, "POST", "/api/clip/rename?c=one.mp4", {"name": "a:b"})
    assert status == 409 and "нельзя" in json.loads(body)["error"]
    assert call(port, "POST", "/api/clip/rename?c=one.mp4", {"nope": 1})[0] == 400
    done = call_json(port, "POST", "/api/clip/rename?c=one.mp4", {"name": "Финал"})
    assert done["file"] == "Финал.mp4" and not clip.exists()
    call_json(port, "DELETE", "/api/clip?c=" + quote("Финал.mp4"))
    assert not list(clips.glob("*.mp4")) and not list(clips.glob("*.json"))

    assert call(port, "DELETE", "/api/clip?c=x.mp4")[0] == 404
    assert call(port, "POST", "/api/clip/rename?c=x.mp4", {"name": "y"})[0] == 404
    assert call(port, "POST", "/api/clip/share?c=x.mp4&do=copy", {})[0] == 404
    assert call(port, "POST", "/api/clip/share?c=x.mp4", {})[0] == 400  # no action
    assert call(port, "POST", "/api/reveal", {"path": "C:/Windows/notepad.exe"})[0] == 404


def test_foreign_host_header_is_rejected(server: tuple[int, Path, StatusApp]) -> None:
    port, _, _ = server
    for path in ("/api/cliplist", "/api/status"):
        assert call(port, "GET", path, headers={"Host": "evil.example:80"})[0] == 403


def test_changes_need_json_from_our_own_origin(server: tuple[int, Path, StatusApp]) -> None:
    port, _, status = server
    form = {"Content-Type": "text/plain"}  # what a cross-site form can send without preflight
    assert call(port, "POST", "/api/restart", {}, headers=form)[0] == 403
    evil = {"Origin": "http://evil.example"}
    assert call(port, "POST", "/api/restart", {}, headers=evil)[0] == 403
    assert not status.quit.is_set()
    ours = {"Origin": f"http://127.0.0.1:{port}"}
    assert call(port, "POST", "/api/restart", {}, headers=ours)[0] == 200
    assert status.quit.is_set()


def test_bad_json_body(server: tuple[int, Path, StatusApp]) -> None:
    port, _, _ = server
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/settings", body=b"{not json", headers=JSON)
    assert conn.getresponse().status == 400
    conn.close()


def test_without_a_config_there_are_no_clips_and_no_crash() -> None:
    library = ClipLibrary(None)
    assert library.listing()["clips"] == [] and library.listing()["error"]
    with pytest.raises(ApiError, match=r"config\.toml"):
        library.find("a.mp4")


def test_the_discord_copy_takes_the_clip_keys_when_asked(
    server: tuple[int, Path, StatusApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    port, clips, _ = server
    clip = clips / "2026-12-11" / "18-00-14_elim-x1.mp4"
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
    server: tuple[int, Path, StatusApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    port, clips, _ = server
    day = clips / "2026-12-11"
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


def test_a_renamed_clip_keeps_its_sidecar_and_shows_its_new_name(tmp_path: Path) -> None:
    out = tmp_path / "clips"
    write_clip(out / "2026-12-14", "15-32-45_elim-x1_s10", 10, datetime(2026, 12, 14, 15, 32))
    write_clip(out / "2026-12-14", "taken", 5, datetime(2026, 12, 14, 15, 40))
    lib = ClipLibrary(None, out)
    file = "2026-12-14/15-32-45_elim-x1_s10.mp4"

    with pytest.raises(ApiError, match="уже есть"):
        lib.rename(file, "taken")
    with pytest.raises(ApiError, match="нельзя"):
        lib.rename(file, 'what?"')
    done = lib.rename(file, "Эйс с крыши.mp4")
    assert done == {"file": "2026-12-14/Эйс с крыши.mp4", "name": "Эйс с крыши.mp4",
                    "title": "Эйс с крыши"}  # fmt: skip
    titles = {c["name"]: c["title"] for c in lib.listing()["clips"]}
    assert titles == {"Эйс с крыши.mp4": "Эйс с крыши", "taken.mp4": None}
    assert not (out / "2026-12-14" / "15-32-45_elim-x1_s10.json").exists()

    with folder_lock(out) as mine:  # a re-encoding pass: clips are rewritten by name
        assert mine
        with pytest.raises(ApiError, match="сжимаются"):
            lib.rename(done["file"], "later")
        with pytest.raises(ApiError, match="сжимаются"):
            lib.delete(done["file"])
    lib.delete(done["file"])
    assert [c["name"] for c in lib.listing()["clips"]] == ["taken.mp4"]
