"""Typed application configuration loaded from `config.toml`."""

from __future__ import annotations

import sys
import tomllib
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from finals_clipper.events import EventType
from finals_clipper.paths import bundled, default_clip_dir

Fraction = Annotated[float, Field(ge=0.0, le=1.0)]
Extent = Annotated[float, Field(gt=0.0, le=1.0)]

# Placeholders a clip file name template may use. Keep in sync with `clips.clip_relative_path`.
FILENAME_FIELDS: dict[str, str] = {
    "date": "2026-12-11",
    "time": "16-20-05",
    "event": "elim",
    "count": "3",
    "events": "elim-x3+death-x1",
    "score": "45",
}

# Keys the save hotkey may be, and their Windows virtual-key codes.
SAVE_HOTKEYS: dict[str, int] = {
    **{f"F{n}": 0x6F + n for n in range(5, 13)},
    "Insert": 0x2D,
    "Home": 0x24,
    "PageUp": 0x21,
    "Pause": 0x13,
    "Num*": 0x6A,
    "Num+": 0x6B,
}

_EPS = 1e-9


class ConfigError(Exception):
    """The configuration file is missing, is not valid TOML, or fails validation."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GameConfig(_Model):
    # Discovery.exe in the game folder is a launcher: it starts
    # Discovery\Binaries\Win64\Discovery-d.exe and exits. Any of these names counts.
    process_names: tuple[str, ...] = Field(
        default=("Discovery-d.exe", "Discovery.exe"), min_length=1
    )


class Roi(_Model):
    """A screen region in fractions of the screen size, so it survives resolution changes."""

    x: Fraction
    y: Fraction
    w: Extent
    h: Extent

    @model_validator(mode="after")
    def _inside_screen(self) -> Self:
        if self.x + self.w > 1.0 + _EPS or self.y + self.h > 1.0 + _EPS:
            raise ValueError("ROI must lie inside the screen (x + w <= 1 and y + h <= 1)")
        return self

    def to_pixels(self, width: int, height: int) -> tuple[int, int, int, int]:
        """Return `(left, top, right, bottom)` in pixels, the region format dxcam expects."""
        if width <= 0 or height <= 0:
            raise ValueError(f"screen size must be positive, got {width}x{height}")
        left = round(self.x * width)
        top = round(self.y * height)
        right = min(width, max(left + 1, round((self.x + self.w) * width)))
        bottom = min(height, max(top + 1, round((self.y + self.h) * height)))
        return left, top, right, bottom


class CaptureConfig(_Model):
    fps: Annotated[int, Field(ge=1, le=240)] = 30
    roi: dict[EventType, Roi] = Field(default_factory=dict)
    # Screen size the templates were cut at. Templates are in pixels: on another screen size
    # they are scaled by the height ratio.
    template_resolution: tuple[Annotated[int, Field(gt=0)], Annotated[int, Field(gt=0)]] | None = (
        None
    )


class DetectionConfig(_Model):
    templates: list[Path] = Field(min_length=1)
    # Sizes to try each template at, relative to how it was cut (at template_resolution).
    # The popup's size depends on the game's HUD settings, and matching does not tolerate
    # a size difference, so list every size your HUD might use.
    scales: list[Annotated[float, Field(gt=0.2, le=3.0)]] = Field(
        default_factory=lambda: [1.0], min_length=1
    )
    threshold: Fraction = 0.82
    # Scores below this need no precise look: the coarse search stops there.
    uncertain_low: Fraction = 0.70
    consecutive_frames: Annotated[int, Field(ge=1)] = 2
    cooldown_s: Annotated[float, Field(ge=0.0)] = 1.2

    @model_validator(mode="after")
    def _uncertain_below_threshold(self) -> Self:
        if self.uncertain_low > self.threshold:
            raise ValueError(
                f"uncertain_low ({self.uncertain_low}) must not exceed threshold ({self.threshold})"
            )
        return self


Seconds = Annotated[float, Field(ge=0.0)]


class ClipWindow(_Model):
    """How much video a clip keeps before and after an event."""

    pre_roll_s: Seconds = 12.0
    post_roll_s: Seconds = 4.0


class ClipEncode(_Model):
    """Re-encoding clips once the game is closed, to lay the held keys on them."""

    # "copy": clips stay as cut. "auto": the best encoder this machine's GPU has (encode.py).
    # Else that encoder: NVIDIA (nvenc), AMD (amf) or Intel (qsv).
    codec: Literal[
        "copy", "auto", "av1_nvenc", "hevc_nvenc", "h264_nvenc",
        "hevc_amf", "h264_amf", "hevc_qsv", "h264_qsv",
    ] = "copy"  # fmt: skip
    # Constant quality on AV1's scale: higher is smaller and worse. HEVC and H.264 get a lower
    # value for the same picture (encode.QUALITY_OFFSET).
    cq: int = Field(34, ge=1, le=51)
    preset: Literal["p1", "p2", "p3", "p4", "p5", "p6", "p7"] = "p6"  # p7: slowest, best
    keyframe_s: Seconds = 2.0  # keyframe interval: seeking in a player

    @property
    def label(self) -> str:
        """What the clip's sidecar records as its encoding."""
        return f"{self.codec} cq{self.cq}"


class ClipConfig(_Model):
    pre_roll_s: Seconds = 12.0
    post_roll_s: Seconds = 4.0
    # Per event type, overriding pre_roll_s / post_roll_s above.
    window: dict[EventType, ClipWindow] = Field(default_factory=dict)
    # An event less than merge_gap_s after the clip's previous one joins the clip, so a chain
    # of kills 10 s and then 14 s apart is one clip...
    merge_gap_s: Seconds = 15.0
    # ...but only this long after its first event, so that pre roll + this + post roll fits
    # the recording buffer ([recording] buffer_s).
    live_chain_s: Seconds = 40.0
    # The key that saves the last hotkey_s seconds as a clip; "none": no key.
    save_hotkey: str = "F8"
    hotkey_s: Annotated[float, Field(gt=0.0, le=85.0)] = 30.0
    # Text put on the clipboard next to a shared clip's file (Discord pastes it with the
    # message); "" for none.
    share_caption: str = "Клип сделан с помощью Finals Clipper"  # noqa: RUF001
    # Note the game keys and mouse buttons held during a match (only while the
    # game is in front), for the key overlay over a clip in the player and on its copies.
    keys: bool = False
    # ...and lay the overlay on the clip file itself when it is compressed after the game.
    keys_on_clip: bool = True
    keys_position: Literal[
        "middle-left", "middle-right", "bottom-left", "bottom-right", "top-left", "top-right"
    ] = "middle-left"
    encode: ClipEncode = Field(default_factory=ClipEncode)

    def keys_burn_position(self) -> str | None:
        """Where the encode lays the key overlay on a clip; None: it does not."""
        return self.keys_position if self.keys and self.keys_on_clip else None

    output_dir: Path
    # Without extension: .mp4 (.mkv if the codec does not fit mp4).
    filename: str = "{time}_{event}-x{count}"

    @property
    def save_key(self) -> str | None:
        """The save hotkey's name ("F8"), None when there is none."""
        return None if self.save_hotkey == "none" else self.save_hotkey

    @field_validator("save_hotkey")
    @classmethod
    def _known_key(cls, value: str) -> str:
        if value not in ("none", *SAVE_HOTKEYS):
            raise ValueError(f"unknown key {value!r}; none or one of: {', '.join(SAVE_HOTKEYS)}")
        return value

    @model_validator(mode="after")
    def _valid_filename_template(self) -> Self:
        if "/" in self.filename or "\\" in self.filename:
            raise ValueError("filename must not contain path separators")
        try:
            rendered = self.filename.format(**FILENAME_FIELDS)
        except (KeyError, IndexError, ValueError) as exc:
            allowed = ", ".join("{" + name + "}" for name in FILENAME_FIELDS)
            raise ValueError(
                f"bad filename template {self.filename!r}; allowed: {allowed}"
            ) from exc
        if not rendered.strip():
            raise ValueError("filename template renders to an empty name")
        return self


def _default_points() -> dict[EventType, float]:
    return {EventType.ELIMINATION: 10.0, EventType.ASSIST: 4.0}


class ScoringConfig(_Model):
    """How interesting a clip is: points per event plus a bonus for a multikill."""

    points: dict[EventType, Annotated[float, Field(ge=0.0)]] = Field(
        default_factory=_default_points
    )
    # Extra points for 1, 2, 3, ... eliminations in one clip; the last value covers more.
    multikill_bonus: list[Annotated[float, Field(ge=0.0)]] = Field(
        default_factory=lambda: [0.0, 10.0, 25.0, 50.0], min_length=1
    )
    # Clips scoring below keep_min_score are deleted keep_low_days after they were cut.
    # keep_min_score = 0 (the default) keeps everything. A renamed clip is never deleted.
    keep_min_score: Annotated[float, Field(ge=0.0)] = 0.0
    keep_low_days: Annotated[float, Field(gt=0.0)] = 7.0
    # All clips together may take at most this many GB; over it, the lowest-scoring (then the
    # oldest) go first. 0 = no limit.
    keep_max_gb: Annotated[float, Field(ge=0.0)] = 0.0


def _default_row_templates() -> dict[EventType, Path]:
    return {
        EventType.ELIMINATION: Path("templates/row_elimination.png"),
        EventType.ASSIST: Path("templates/row_assist.png"),
    }


class PlayerStateConfig(_Model):
    """Ignore events that are not the player's own.

    While the player is dead (killcam, spectating a teammate, team wiped) the game shows a
    red bar across the whole bottom of the screen, and the spectated teammate's kills and
    assists get the same popups as the player's. An event whose popup appears while the bar
    is up is dropped. Deciding by the moment the popup appears keeps a kill made just before
    dying: its popup stays on screen for ~3.5 s, into the death screen.
    """

    gate_while_dead: bool = True
    # Top edge of the bar as a fraction of the screen height (1006 px of 1080).
    dead_bar_top: Annotated[float, Field(gt=0.5, lt=0.99)] = 0.931
    # Share of the width the bar's top edge must span: death screens 0.92-1.00, alive
    # 0.26-0.43 (red floors included).
    dead_bar_min_edge: Annotated[float, Field(gt=0.0, le=1.0)] = 0.7
    # Share of the bar's pixels that must have a red hue: death screens 0.89-0.94.
    dead_bar_min_red: Annotated[float, Field(gt=0.0, le=1.0)] = 0.5
    # An event seen while dead is still the player's own if its popup has the yellow score
    # row ("ELIMINATION | +250", "ASSIST | +100"): a spectated teammate's has none. These
    # are the row's words, as yellowness maps cut at capture.template_resolution; a kind
    # without one (revive) is always dropped while dead.
    own_row_templates: dict[EventType, Path] = Field(default_factory=_default_row_templates)
    # Own events 0.81-1.00, spectated teammates' 0.14-0.47 (30 reviewed recordings).
    own_row_threshold: Annotated[float, Field(gt=0.0, le=1.0)] = 0.65


class SessionConfig(_Model):
    """The session: the app waits for the game, keeps the recording buffer during a match and
    saves clips from it. Runs inside the app or on its own (`finals-clipper session`)."""

    enabled: bool = False
    start_after_s: Seconds = 3.0  # the game must be seen this long before the capture starts
    stop_after_s: Seconds = 15.0  # and gone this long before it stops (launcher hand-off)
    min_free_gb: Annotated[float, Field(ge=0.0)] = 20.0  # warn below this on the clips' drive
    log_file: Path = Path("logs/session.log")
    dry_run: bool = False  # log the clips it would save, save none
    # During a match only save the buffer; cut the clips out of the saved files once it is
    # over (the game keeps the disk to itself mid-fight).
    cut_after_match: bool = True
    # A Windows notification when a match ends (its clips) and when the hotkey saved a clip.
    notify: bool = True
    # A match starts once its HUD has been on screen for match_start_s, and ends once neither
    # the HUD nor the death bar has been seen for match_end_s.
    match_start_s: Seconds = 2.0
    match_end_s: Seconds = 30.0
    match_template: Path = Path("templates/match_hud.png")
    match_threshold: Annotated[float, Field(gt=0.0, le=1.0)] = 0.6


class RecordingConfig(_Model):
    """The game's window captured by ffmpeg into a rolling buffer on disk (`recorder.py`)."""

    # NVIDIA's encoders take the captured picture straight from the GPU.
    codec: Literal["hevc_nvenc", "h264_nvenc", "av1_nvenc"] = "hevc_nvenc"
    cq: int = Field(23, ge=1, le=51)  # constant quality: higher is smaller and worse
    fps: int = Field(60, ge=24, le=240)
    # Seconds kept: pre_roll + live_chain + post_roll must fit (see [clip] live_chain_s).
    buffer_s: Seconds = 90.0
    audio: bool = True  # the game's sound (only the game's: not Discord, not the microphone)
    # The rolling buffer's folder; empty: ".buffer" in the clips' folder.
    folder: Path | None = None
    detector_width: int = Field(1280, ge=320)  # frames for the match HUD detector


class AppSection(_Model):
    """The app itself."""

    # Show the developer's tools: what the detector sees, every setting and the raw
    # config.toml. Off: what a player needs.
    developer: bool = False
    # "auto": as Windows (Russian if its language, format or a keyboard is Russian-speaking).
    language: Literal["auto", "ru", "en"] = "auto"


class AppConfig(_Model):
    app: AppSection = Field(default_factory=AppSection)
    game: GameConfig = Field(default_factory=GameConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    detection: dict[EventType, DetectionConfig] = Field(default_factory=dict)
    player_state: PlayerStateConfig = Field(default_factory=PlayerStateConfig)
    clip: ClipConfig
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    recording: RecordingConfig = Field(default_factory=RecordingConfig)

    @model_validator(mode="after")
    def _every_detected_event_has_roi(self) -> Self:
        missing = sorted(kind.value for kind in self.detection if kind not in self.capture.roi)
        if missing:
            raise ValueError(f"no capture.roi for detected event(s): {', '.join(missing)}")
        return self


# What configs of earlier versions hold and this one no longer has: OBS, recording whole
# matches and reviewing them. Such a file loads as it is, without them.
_RETIRED_SECTIONS = ("obs", "review", "storage")
_RETIRED_KEYS: dict[str, tuple[str, ...]] = {
    "game": ("require_foreground",),
    "clip": ("max_extension_s",),
    "session": (
        "process", "process_during_game", "delete_source", "match_only", "mode", "recorder",
    ),
}  # fmt: skip


def _table(raw: dict[str, Any], name: str) -> dict[str, Any]:
    found = raw.get(name)
    return found if isinstance(found, dict) else {}


def drop_retired(raw: dict[str, Any]) -> None:
    """Bring an earlier version's config up to date, in place: retired keys go, the save
    hotkey moves from [obs] to [clip], and [builtin] is [recording] now."""
    hotkey = _table(raw, "obs").get("save_hotkey")
    if hotkey is not None and isinstance(raw.get("clip"), dict):
        raw["clip"].setdefault("save_hotkey", hotkey)
    if "builtin" in raw:
        old = raw.pop("builtin")
        raw["recording"] = {**old, **_table(raw, "recording")} if isinstance(old, dict) else old
    for section in _RETIRED_SECTIONS:
        raw.pop(section, None)
    for section, keys in _RETIRED_KEYS.items():
        for key in keys:
            _table(raw, section).pop(key, None)
    _table(_table(raw, "clip"), "encode").pop("between_matches", None)
    for rule in _table(raw, "detection").values():
        if isinstance(rule, dict):
            rule.pop("ocr_keywords", None)


def ensure_config(path: Path) -> bool:
    """Write the app's default config to `path` if there is none; True if it did.

    The clips go to the user's Videos folder; everything else is the tuned defaults.
    """
    if path.exists():
        return False
    text = resources.files("finals_clipper").joinpath("default_config.toml").read_text("utf-8")
    clip_dir = default_clip_dir().as_posix()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".tmp")
    part.write_text(text.replace("{clip_dir}", clip_dir), encoding="utf-8", newline="\n")
    part.replace(path)
    return True


def read_config_text(path: Path) -> str:
    """A config file's text: UTF-8 (with or without a BOM), or the system's ANSI code page
    when an editor saved it so (Notepad's "ANSI"); the app writes it back as UTF-8."""
    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("mbcs" if sys.platform == "win32" else "latin-1", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")  # as read_text does


def load_config(path: Path) -> AppConfig:
    """Load and validate a config file.

    Relative paths (templates, output_dir) are resolved against the config file's folder,
    so the app behaves the same whatever the current directory is.
    """
    try:
        text = read_config_text(path)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
    return parse_config(text, path.parent.resolve(), name=str(path))


def parse_config(text: str, base: Path, *, name: str = "config") -> AppConfig:
    """Validate a config's TOML text; relative paths are resolved against `base`."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{name}: invalid TOML: {exc}") from exc
    drop_retired(raw)
    try:
        config = AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"{name}: {exc}") from exc
    return _resolve_paths(config, base)


def _resolve_paths(config: AppConfig, base: Path) -> AppConfig:
    def resolve(p: Path) -> Path:
        return p if p.is_absolute() else base / p

    def asset(p: Path) -> Path:
        """A template: next to the config if it is there, else the app's own copy."""
        here = resolve(p)
        if p.is_absolute() or here.exists():
            return here
        return bundled(p) or here

    detection = {
        kind: rule.model_copy(update={"templates": [asset(t) for t in rule.templates]})
        for kind, rule in config.detection.items()
    }
    clip = config.clip.model_copy(update={"output_dir": resolve(config.clip.output_dir)})
    session = config.session.model_copy(
        update={
            "log_file": resolve(config.session.log_file),
            "match_template": asset(config.session.match_template),
        }
    )
    rows = {kind: asset(p) for kind, p in config.player_state.own_row_templates.items()}
    player_state = config.player_state.model_copy(update={"own_row_templates": rows})
    return config.model_copy(
        update={
            "detection": detection,
            "clip": clip,
            "session": session,
            "player_state": player_state,
        }
    )
