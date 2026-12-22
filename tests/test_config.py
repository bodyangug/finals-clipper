from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from finals_clipper.config import (
    AppConfig,
    ClipConfig,
    ConfigError,
    DetectionConfig,
    Roi,
    load_config,
)
from finals_clipper.events import EventType

DEFAULT_CONFIG = (
    Path(__file__).resolve().parents[1] / "src" / "finals_clipper" / "default_config.toml"
)

MINIMAL = """
[capture.roi.elimination]
x = 0.4
y = 0.5
w = 0.2
h = 0.1

[detection.elimination]
templates = ["templates/elim.png"]

[clip]
output_dir = "clips"
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_default_config_is_valid() -> None:
    config = load_config(DEFAULT_CONFIG)
    assert config.game.process_names == ("Discovery-d.exe", "Discovery.exe")
    assert EventType.ELIMINATION in config.detection
    assert config.recording.codec == "hevc_nvenc" and config.session.enabled


def test_defaults_and_relative_paths(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL))
    rule = config.detection[EventType.ELIMINATION]
    assert rule.threshold == pytest.approx(0.82)
    assert rule.consecutive_frames == 2
    assert rule.templates == [tmp_path.resolve() / "templates" / "elim.png"]
    assert config.clip.output_dir == tmp_path.resolve() / "clips"
    assert config.recording.buffer_s == 90


def test_absolute_paths_are_kept(tmp_path: Path) -> None:
    text = MINIMAL.replace('output_dir = "clips"', 'output_dir = "D:/Clips/TheFinals"')
    assert load_config(write(tmp_path, text)).clip.output_dir == Path("D:/Clips/TheFinals")


def test_missing_file_and_bad_toml_raise_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(write(tmp_path, "[clip\n"))


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="treshold"):
        load_config(write(tmp_path, MINIMAL + "\n[game]\ntreshold = 1\n"))


def test_detection_without_roi_is_rejected(tmp_path: Path) -> None:
    text = MINIMAL + '\n[detection.death]\ntemplates = ["templates/death.png"]\n'
    with pytest.raises(ConfigError, match=r"no capture\.roi for detected event"):
        load_config(write(tmp_path, text))


def test_unknown_event_type_is_rejected(tmp_path: Path) -> None:
    text = MINIMAL + '\n[detection.headshot]\ntemplates = ["x.png"]\n'
    with pytest.raises(ConfigError, match="headshot"):
        load_config(write(tmp_path, text))


@pytest.mark.parametrize(
    "roi",
    [
        {"x": 0.9, "y": 0.1, "w": 0.2, "h": 0.1},  # sticks out on the right
        {"x": 0.1, "y": 0.95, "w": 0.1, "h": 0.1},  # sticks out at the bottom
        {"x": -0.1, "y": 0.1, "w": 0.1, "h": 0.1},
        {"x": 0.1, "y": 0.1, "w": 0.0, "h": 0.1},
    ],
)
def test_bad_roi_is_rejected(roi: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        Roi.model_validate(roi)


def test_roi_to_pixels() -> None:
    roi = Roi(x=0.40, y=0.55, w=0.20, h=0.12)
    assert roi.to_pixels(2560, 1440) == (1024, 792, 1536, 965)
    assert Roi(x=0.0, y=0.0, w=1.0, h=1.0).to_pixels(1920, 1080) == (0, 0, 1920, 1080)
    with pytest.raises(ValueError):
        roi.to_pixels(0, 1080)


def test_uncertain_zone_must_be_below_threshold() -> None:
    with pytest.raises(ValidationError, match="uncertain_low"):
        DetectionConfig(templates=[Path("a.png")], threshold=0.7, uncertain_low=0.8)


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("{time}_{weapon}", "bad filename template"),
        ("{time", "bad filename template"),
        ("{date}/{time}", "path separators"),
        ("   ", "empty name"),
    ],
)
def test_bad_filename_template_is_rejected(template: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        ClipConfig(output_dir=Path("clips"), filename=template)


OLD = """
[obs]
port = 4455
password_env = "OBS_WS_PASSWORD"
save_hotkey = "F9"

[obs.process]
exe = "C:/obs/obs64.exe"

[review]
recordings_dirs = ["D:/recordings"]

[storage]
max_gb = 100

[builtin]
cq = 20
audio = false

[session]
enabled = true
mode = "live"
recorder = "builtin"
match_only = true
delete_source = false
"""


def test_a_config_of_an_earlier_version_loads(tmp_path: Path) -> None:
    text = MINIMAL.replace(
        'output_dir = "clips"', 'output_dir = "clips"\nmax_extension_s = 10.0'
    ).replace("[detection.elimination]", "[detection.elimination]\nocr_keywords = []")
    config = load_config(write(tmp_path, text + OLD))
    assert config.session.enabled
    assert config.clip.save_key == "F9"  # moved from [obs]
    assert (config.recording.cq, config.recording.audio) == (20, False)  # was [builtin]

    both = text + OLD + "\n[recording]\ncq = 28\n"  # what the settings page writes now
    config = load_config(write(tmp_path, both))
    assert (config.recording.cq, config.recording.audio) == (28, False)


def test_the_new_place_of_the_save_key_wins(tmp_path: Path) -> None:
    text = MINIMAL + 'save_hotkey = "none"\n' + OLD
    assert load_config(write(tmp_path, text)).clip.save_key is None


def test_config_is_immutable(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL))
    with pytest.raises(ValidationError):
        config.game.process_names = ("other.exe",)  # type: ignore[misc]


def test_validate_from_plain_dict() -> None:
    raw: dict[str, Any] = {"clip": {"output_dir": "clips"}}
    assert AppConfig.model_validate(raw).detection == {}
