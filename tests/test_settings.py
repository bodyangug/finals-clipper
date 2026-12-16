from __future__ import annotations

import http.client
import json
import os
import threading
from pathlib import Path

import pytest
from test_ui import no_game, write_config

from finals_clipper import userenv
from finals_clipper.config import load_config
from finals_clipper.review.library import Library
from finals_clipper.review.server import LibraryApp
from finals_clipper.settings import (
    SETTINGS,
    SettingsError,
    apply_changes,
    coerce,
    read_settings,
    save_changes,
    save_text,
)
from finals_clipper.ui.server import StatusApp
from finals_clipper.web import start_server

COMMENTED = """\
# Top comment stays.
[clip]
output_dir = "clips"   # where clips go
pre_roll_s = 12.0

[clip.encode]
codec = "av1_nvenc"
cq = 34                # quality

[session]
enabled = true
mode = "live"
"""


def test_changes_keep_comments_and_untouched_lines() -> None:
    out = apply_changes(
        COMMENTED,
        {
            "clip.encode.cq": "30",
            "session.delete_source": True,
            "session.dry_run": True,
            "obs.port": 4456,
        },
    )
    assert "# Top comment stays." in out and "# where clips go" in out
    assert "cq = 30                # quality" in out
    assert "delete_source = true" in out and "dry_run = true" in out
    assert "[obs]" in out and "port = 4456" in out
    assert 'mode = "live"' in out and "pre_roll_s = 12.0" in out


def test_empty_optional_values_remove_their_key() -> None:
    out = apply_changes(COMMENTED + '\n[review]\nhwaccel = "cuda"\n', {"review.hwaccel": ""})
    assert "hwaccel" not in out


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("clip.encode.cq", 99, "не больше 51"),
        ("clip.encode.cq", "3.5", "целое"),
        ("clip.pre_roll_s", "abc", "не число"),
        ("clip.pre_roll_s", "nan", "не число"),
        ("clip.pre_roll_s", -1, "не меньше 0"),
        ("session.dry_run", "yes", "да/нет"),
        ("session.mode", "turbo", "можно только"),
        ("clip.output_dir", "", "не может быть пустым"),
        ("obs.port", True, "число"),
    ],
)
def test_bad_values_are_refused(key: str, value: object, message: str) -> None:
    with pytest.raises(SettingsError, match=message):
        coerce(SETTINGS[key], value)


def test_unknown_keys_and_a_decimal_comma() -> None:
    with pytest.raises(SettingsError, match="неизвестная"):
        apply_changes(COMMENTED, {"obs.password": "x"})
    assert coerce(SETTINGS["clip.pre_roll_s"], "7,5") == 7.5
    assert coerce(SETTINGS["review.recordings_dirs"], "D:/a\n\n E:/b ") == ["D:/a", "E:/b"]


def test_a_file_that_would_not_load_is_not_written(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(SettingsError, match="live"):  # live needs match_only
        save_text(path, before + "\n[session]\nmode = 'live'\nmatch_only = false\n")
    with pytest.raises(SettingsError, match="TOML"):
        save_text(path, before + "\n[[[nope")
    assert path.read_text(encoding="utf-8") == before
    assert not (tmp_path / "config.toml.bak").exists()

    save_changes(path, {"clip.post_roll_s": 6})
    assert load_config(path).clip.post_roll_s == 6
    assert (tmp_path / "config.toml.bak").read_text(encoding="utf-8") == before


def test_the_form_shows_the_file_or_the_defaults(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    form = read_settings(path)
    items = {i["key"]: i for s in form["sections"] for i in s["items"]}
    assert set(items) == set(SETTINGS)
    assert items["clip.output_dir"]["value"] == "clips"  # from the file, as written
    assert items["clip.encode.cq"]["value"] == 34  # not in the file: the default
    assert items["review.hwaccel"]["value"] == ""
    assert form["text"] == path.read_text(encoding="utf-8")


def test_the_obs_password_goes_to_a_user_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    written: dict[str, str | None] = {}
    monkeypatch.delenv("FC_TEST_PW", raising=False)
    userenv.set_user_var("FC_TEST_PW", "s3cret", write=written.__setitem__)
    assert written == {"FC_TEST_PW": "s3cret"} and os.environ["FC_TEST_PW"] == "s3cret"
    userenv.set_user_var("FC_TEST_PW", "", write=written.__setitem__)
    assert written == {"FC_TEST_PW": None} and "FC_TEST_PW" not in os.environ
    assert userenv.describe("FC_TEST_PW", stored=lambda _: True) == {"here": False, "saved": True}
    with pytest.raises(ValueError, match="недопустимо"):
        userenv.set_user_var("BAD NAME", "x", write=written.__setitem__)


def _call(port: int, method: str, path: str, body: object = None) -> tuple[int, dict]:  # type: ignore[type-arg]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
    res = conn.getresponse()
    return res.status, json.loads(res.read() or b"{}")


def test_settings_over_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_config(tmp_path)
    config = load_config(path)
    written: dict[str, str | None] = {}
    real = userenv.set_user_var
    monkeypatch.setattr(
        userenv,
        "set_user_var",
        lambda name, value: real(name, value, write=written.__setitem__),
    )
    monkeypatch.setattr(userenv, "_read_registry", lambda name: name in written)
    monkeypatch.delenv("OBS_WS_PASSWORD", raising=False)
    app = StatusApp(path, None, locate=no_game)
    server = start_server(LibraryApp(Library([], lambda: config)), app)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, form = _call(port, "GET", "/api/settings")
        assert status == 200 and form["obs_password"] == {
            "name": "OBS_WS_PASSWORD",
            "here": False,
            "saved": False,
        }
        assert form["can_restart"] is False
        assert form["developer"] is False  # a player's view: no developer's tools
        advanced = {i["key"] for s in form["sections"] for i in s["items"] if i["advanced"]}
        assert {"capture.fps", "obs.port", "session.mode"} <= advanced
        assert "clip.output_dir" not in advanced and "app.developer" not in advanced
        _, status_data = _call(port, "GET", "/api/status")
        assert status_data["developer"] is False

        status, form = _call(port, "POST", "/api/settings", {"changes": {"app.developer": True}})
        assert status == 200 and form["developer"] is True

        status, form = _call(port, "POST", "/api/settings", {"changes": {"clip.post_roll_s": 5}})
        assert status == 200 and load_config(path).clip.post_roll_s == 5
        assert app.config is not None and app.config.clip.post_roll_s == 5  # re-read at once

        caption = {"clip.share_caption": " "}  # empty: no caption, not a mistake
        status, _ = _call(port, "POST", "/api/settings", {"changes": caption})
        assert status == 200 and load_config(path).clip.share_caption == ""

        status, err = _call(port, "POST", "/api/settings", {"changes": {"clip.encode.cq": 0}})
        assert status == 400 and "не меньше 1" in err["error"]

        status, err = _call(port, "POST", "/api/settings/text", {"text": "[clip]\nnope = 1\n"})
        assert status == 400 and "clip" in err["error"]
        assert load_config(path).clip.post_roll_s == 5  # untouched

        status, data = _call(port, "POST", "/api/settings/obs-password", {"password": "pw"})
        assert status == 200 and data["obs_password"] == {"here": True, "saved": True}
        assert written == {"OBS_WS_PASSWORD": "pw"}
        _, form = _call(port, "GET", "/api/settings")
        assert "pw" not in json.dumps(form["obs_password"])  # never sent back

        from finals_clipper import report, share

        shown: list[Path] = []
        monkeypatch.setattr(share, "reveal", shown.append)
        monkeypatch.setattr(report, "machine_info", lambda exe=None: {"gpu": "test"})
        status, made = _call(port, "POST", "/api/report", {})
        assert status == 200 and shown == [Path(made["report"])]
        assert Path(made["report"]).parent == path.parent / "logs"

        status, err = _call(port, "POST", "/api/restart", {})
        assert status == 400 and not app.quit.is_set()
        app.can_restart = True
        status, _ = _call(port, "POST", "/api/restart", {})
        assert status == 200 and app.quit.is_set() and app.restart_requested
    finally:
        os.environ.pop("OBS_WS_PASSWORD", None)
        server.shutdown()
        server.server_close()
