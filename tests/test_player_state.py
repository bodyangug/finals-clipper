from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from finals_clipper.config import AppConfig, PlayerStateConfig
from finals_clipper.detectors.player_state import DeathBar, red_share, split_by_life
from finals_clipper.events import EventType, GameEvent, Timestamp
from finals_clipper.media import PixelRegion
from finals_clipper.process import gate_dead

BAR_RED = (75, 49, 207)  # BGR, measured on the game's death screens
BAR = DeathBar()


def screen(
    *,
    bar: bool = False,
    red_floor: bool = False,
    dim: float = 1.0,
    size: tuple[int, int] = (1280, 720),
) -> np.ndarray:
    width, height = size
    frame = np.full((height, width, 3), 90, dtype=np.uint8)
    if red_floor:  # a red floor across the whole width, from the middle of the screen down
        rows = np.linspace(150, 230, height - height // 2).astype(np.uint8)[:, None]
        frame[height // 2 :, :, 2] = rows
        frame[height // 2 :, :, :2] = (30, 20)
    if bar:
        top = round(0.931 * height)
        frame[top:, :] = np.array(BAR_RED) * dim
        frame[top + 15 : top + 30, width * 7 // 16 : width * 9 // 16] = 255 * dim  # white text
    return frame


def event(t: float, kind: EventType = EventType.ELIMINATION) -> GameEvent:
    return GameEvent(kind, Timestamp(mono=t, wall=datetime(2026, 12, 11, 22, 0)), 0.95)


def test_bar_across_the_bottom_means_dead() -> None:
    assert BAR.is_dead(screen(bar=True))
    reading = BAR.read(screen(bar=True))
    assert reading.edge > 0.9 and reading.red > 0.85
    assert not BAR.is_dead(screen())
    # A red floor over the whole width: red enough, but no straight edge where the bar starts.
    floor = BAR.read(screen(red_floor=True))
    assert floor.red > 0.9 and floor.edge < 0.1 and not BAR.is_dead(screen(red_floor=True))
    assert BAR.is_dead(screen(bar=True, red_floor=True))
    assert BAR.is_dead(screen(bar=True, dim=0.5))  # darkened by the scoreboard: same hue
    assert BAR.is_dead(screen(bar=True, size=(2560, 1440)))
    assert red_share(np.zeros((0, 0, 3), dtype=np.uint8)) == 0.0


def test_obs_screenshots_with_alpha_read_the_same() -> None:
    # The session follows the match on OBS screenshots, which are BGRA.
    for kind in ({"bar": True}, {}, {"red_floor": True}):
        bgr = screen(**kind)  # type: ignore[arg-type]
        bgra = np.dstack([bgr, np.full(bgr.shape[:2], 255, np.uint8)])
        assert BAR.read(bgra) == BAR.read(bgr)
        assert BAR.is_dead(bgra) == bool(kind.get("bar"))


def test_bar_region_and_strip() -> None:
    region = BAR.region(2560, 1440)
    assert (region.left, region.right, region.bottom) == (77, 2483, 1427)
    assert region.top < round(0.931 * 1440) - 10
    r = BAR.region(1280, 720)
    strip = screen(bar=True)[r.top : r.bottom, r.left : r.right]
    assert BAR.strip_is_dead(strip, 720)
    assert not BAR.strip_is_dead(screen()[r.top : r.bottom, r.left : r.right], 720)


def test_split_by_life_decides_by_when_the_popup_appeared() -> None:
    events = [event(9.6), event(12.0, EventType.ASSIST), event(30.0)]
    kept, dropped = split_by_life(events, lambda t: 10.0 <= t < 20.0)  # dead from 10 to 20 s
    # The kill at 9.6 s is still on screen at 10 s, but it appeared while alive: kept.
    assert [e.at.mono for e in kept] == [9.6, 30.0]
    assert [(e.kind, e.at.mono) for e in dropped] == [(EventType.ASSIST, 12.0)]


def config(gate: bool = True) -> AppConfig:
    return AppConfig.model_validate(
        {
            "clip": {"output_dir": "clips"},
            "player_state": PlayerStateConfig(gate_while_dead=gate).model_dump(),
        }
    )


def test_gate_dead_reads_one_strip_per_event() -> None:
    from finals_clipper.media import VideoInfo

    info = VideoInfo(width=1280, height=720, duration_s=60.0, fps=30.0, codec="h264")
    asked: list[tuple[float, PixelRegion]] = []

    def read(video: Path, t: float, region: PixelRegion) -> np.ndarray:
        asked.append((t, region))
        full = screen(bar=t >= 10.0)
        return full[region.top : region.bottom, region.left : region.right]

    events = [event(5.0), event(11.0)]
    kept, dropped = gate_dead(Path("x.mkv"), info, events, config(), read=read)
    assert [e.at.mono for e in kept] == [5.0] and [e.at.mono for e in dropped] == [11.0]
    assert [t for t, _ in asked] == [5.0, 11.0]
    assert asked[0][1] == BAR.region(1280, 720)

    asked.clear()
    kept, dropped = gate_dead(Path("x.mkv"), info, events, config(gate=False), read=read)
    assert len(kept) == 2 and not dropped and not asked  # switched off: nothing is read


def test_config_defaults_and_validation() -> None:
    cfg = PlayerStateConfig()
    assert cfg.gate_while_dead and (cfg.dead_bar_min_edge, cfg.dead_bar_min_red) == (0.7, 0.5)
    assert DeathBar.from_config(cfg) == DeathBar()
    with pytest.raises(ValueError):
        PlayerStateConfig(dead_bar_min_edge=0.0)
