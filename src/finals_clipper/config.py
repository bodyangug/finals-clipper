"""Typed application configuration loaded from `config.toml`."""

from __future__ import annotations

import os
import sys
import tomllib
from importlib import resources
from pathlib import Path
from typing import Annotated, Literal, Self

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
    require_foreground: bool = True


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
    # Screen size the templates were cut at. Templates are in pixels: on another frame size
    # (a 1080p recording of a 1440p game) they are scaled by the height ratio.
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
    uncertain_low: Fraction = 0.70
    consecutive_frames: Annotated[int, Field(ge=1)] = 2
    cooldown_s: Annotated[float, Field(ge=0.0)] = 1.2
    ocr_keywords: list[str] = Field(default_factory=list)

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
    """Re-encoding cut clips (out of matches): a stream copy keeps OBS's bitrate."""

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
    # Re-encode between matches too (in the game's menus; a match start stops it after the
    # clip at hand), not only once the game is closed. Needs the match HUD (match_only).
    between_matches: bool = True

    @property
    def label(self) -> str:
        """What the clip's sidecar records as its encoding."""
        return f"{self.codec} cq{self.cq}"


class ClipConfig(_Model):
    pre_roll_s: Seconds = 12.0
    post_roll_s: Seconds = 4.0
    # Per event type, overriding pre_roll_s / post_roll_s above.
    window: dict[EventType, ClipWindow] = Field(default_factory=dict)
    max_extension_s: Seconds = 10.0  # scans: a moment to review groups events this close
    # Live mode: a clip chains events (merge_gap_s) up to this long after its first, so that
    # pre roll + this + post roll fits OBS's replay buffer (90 s).
    live_chain_s: Seconds = 40.0
    # Live mode: a clip saved with the hotkey keeps this much video before the key press.
    hotkey_s: Annotated[float, Field(gt=0.0, le=85.0)] = 30.0
    # Text put on the clipboard next to a shared clip's file (Discord pastes it with the
    # message); "" for none.
    share_caption: str = "Клип сделан с помощью Finals Clipper"  # noqa: RUF001
    # Live mode: note the game keys and mouse buttons held during a match (only while the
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

    # Cutting a recording: an event less than merge_gap_s after the clip's previous event joins
    # the clip, so a chain of kills 10 s and then 14 s apart is one clip.
    merge_gap_s: Seconds = 15.0
    output_dir: Path
    # Without extension: the clip keeps the extension of the file OBS wrote (.mp4, .mkv, ...).
    filename: str = "{time}_{event}-x{count}"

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


class ObsProcessConfig(_Model):
    manage: bool = True
    exe: Path = Path("C:/Program Files/obs-studio/bin/64bit/obs64.exe")
    profile: str = "FinalsClipper"
    collection: str = "FinalsClipper"
    startup_timeout_s: Annotated[float, Field(gt=0.0)] = 30.0
    close_delay_s: Annotated[float, Field(ge=0.0)] = 60.0


# Keys the save hotkey may be (OBS's key names); "" binds none.
SAVE_HOTKEYS: dict[str, str] = {
    **{f"F{n}": f"OBS_KEY_F{n}" for n in range(5, 13)},
    "Insert": "OBS_KEY_INSERT",
    "Home": "OBS_KEY_HOME",
    "PageUp": "OBS_KEY_PAGEUP",
    "Pause": "OBS_KEY_PAUSE",
    "Num*": "OBS_KEY_NUMASTERISK",
    "Num+": "OBS_KEY_NUMPLUS",
}


class ObsConfig(_Model):
    host: str = "localhost"
    port: Annotated[int, Field(ge=1, le=65535)] = 4455
    password_env: str = "OBS_WS_PASSWORD"
    # The key OBS saves its replay buffer with ("Настроить OBS" binds it); live mode cuts the
    # last clip.hotkey_s of each such save into a clip. "none": no key.
    save_hotkey: str = "F8"
    process: ObsProcessConfig = Field(default_factory=ObsProcessConfig)

    def password(self) -> str | None:
        """Read the WebSocket password from the environment; it is never stored in the file."""
        return os.environ.get(self.password_env) or None

    @property
    def save_key(self) -> str | None:
        """The save hotkey's name ("F8"), None when there is none."""
        return self.save_hotkey if self.save_hotkey in SAVE_HOTKEYS else None

    @field_validator("save_hotkey")
    @classmethod
    def _known_key(cls, value: str) -> str:
        if value not in ("none", *SAVE_HOTKEYS):
            raise ValueError(f"unknown key {value!r}; none or one of: {', '.join(SAVE_HOTKEYS)}")
        return value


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


class ReviewConfig(_Model):
    """The recordings dashboard (`finals-clipper review`)."""

    # Folders whose video files the dashboard lists (not their subfolders).
    recordings_dirs: list[Path] = Field(default_factory=list)
    # Frames scored per second when a recording is scanned for review. The streak lengths in
    # [detection] count frames at capture.fps, so keep this equal to it.
    fps: Annotated[float, Field(gt=0, le=240)] = 30.0
    hwaccel: str | None = None  # ffmpeg hardware decoding for scans, e.g. "cuda"
    # Frames template-matched at once while scanning (also when a session recording is
    # processed). Matching, not decoding, is the slow part: one thread does ~1.4x real time.
    scan_threads: Annotated[int, Field(ge=1, le=64)] = 8
    # Preview frames of the recordings (small JPEGs, made once per recording).
    cache_dir: Path = Path(".cache")


class SessionConfig(_Model):
    """Session mode: OBS records the whole game session, clips are cut from it afterwards.

    Runs inside the app (`finals-clipper ui`) or on its own (`finals-clipper session`).
    """

    enabled: bool = False
    start_after_s: Seconds = 3.0  # the game must be seen this long before recording starts
    stop_after_s: Seconds = 15.0  # and gone this long before it stops (launcher hand-off)
    process: bool = True  # cut clips from the recording once the game has exited
    # Cut a match's clips while the game still runs (the next match). Off: the scan takes
    # the GPU and 8 cores, so it waits until the game has exited.
    process_during_game: bool = False
    # Delete the session recording after its clips are cut. Off while recordings are still
    # being reviewed: they are the labelled dataset.
    delete_source: bool = False
    min_free_gb: Annotated[float, Field(ge=0.0)] = 20.0  # warn below this on the record drive
    log_file: Path = Path("logs/session.log")
    # Record matches only, not the menus: OBS runs from game start, looks at the game every
    # couple of seconds and records while the match HUD is on screen, or the death bar once
    # recording. A match starts once the HUD has been seen for match_start_s and ends once
    # neither has been seen for match_end_s: each tournament round is its own recording.
    match_only: bool = True
    # "record": OBS records each match, clips are cut from the recording after the game.
    # "live": OBS keeps its replay buffer during a match, and each clip is saved from it
    # moments after its events; no recording (needs match_only and the replay buffer on).
    mode: Literal["record", "live"] = "record"
    # Who captures the game in live mode: "obs" (OBS's replay buffer) or "builtin" (the app
    # itself, through ffmpeg: no OBS needed; [builtin]).
    recorder: Literal["obs", "builtin"] = "obs"
    dry_run: bool = False  # live mode: log the clips it would save, save none
    # Live mode: during a match only save the buffer; cut the clips out of the saved files
    # once it is over (the game keeps the disk to itself mid-fight).
    cut_after_match: bool = True
    # A Windows notification when a match ends (its clips) and when the hotkey saved a clip.
    notify: bool = True
    match_start_s: Seconds = 2.0
    match_end_s: Seconds = 30.0
    match_template: Path = Path("templates/match_hud.png")
    match_threshold: Annotated[float, Field(gt=0.0, le=1.0)] = 0.6

    @model_validator(mode="after")
    def _live_needs_matches(self) -> Self:
        if self.mode == "live" and not self.match_only:
            raise ValueError("session.mode = 'live' needs match_only = true")
        if self.recorder == "builtin" and self.mode != "live":
            raise ValueError("session.recorder = 'builtin' needs mode = 'live'")
        return self


class BuiltinConfig(_Model):
    """The built-in recorder ([session] recorder = "builtin"): the game's window captured
    by ffmpeg into a rolling buffer on disk (`builtin_capture.py`)."""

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


class StorageConfig(_Model):
    """Old session recordings are deleted once they have served (see `storage.py`).

    Only recordings that are scanned and not reviewed: a reviewed one is labelled data, an
    unscanned one may still need its clips cut.
    """

    keep_days: Annotated[float, Field(ge=0.0)] = 7.0  # 0: never by age
    max_gb: Annotated[float, Field(ge=0.0)] = 0.0  # all recordings at most this big; 0: no limit


class AppSection(_Model):
    """The app itself."""

    # Show the developer's tools: recordings and their labelling, what the detector sees,
    # every setting and the raw config.toml. Off: what a player needs.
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
    obs: ObsConfig = Field(default_factory=ObsConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    builtin: BuiltinConfig = Field(default_factory=BuiltinConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)

    @model_validator(mode="after")
    def _every_detected_event_has_roi(self) -> Self:
        missing = sorted(kind.value for kind in self.detection if kind not in self.capture.roi)
        if missing:
            raise ValueError(f"no capture.roi for detected event(s): {', '.join(missing)}")
        return self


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
    review = config.review.model_copy(
        update={
            "recordings_dirs": [resolve(d) for d in config.review.recordings_dirs],
            "cache_dir": resolve(config.review.cache_dir),
        }
    )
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
            "review": review,
            "session": session,
            "player_state": player_state,
        }
    )
