"""Set up OBS for finals-clipper (plan, phase 0) by editing its settings files.

Run with OBS closed: OBS rewrites these files when it exits. Everything it changes is
backed up first to %APPDATA%\\obs-studio\\finals-clipper-backup-<time>.

What it does:
- profile FinalsClipper (a copy of the current one): advanced output, mkv recording into
  --rec-path, NVENC H.264 CQP 20 with a keyframe every second (clips are cut on keyframes),
  no automatic remux to mp4, Replay Buffer 90 s / 1500 MB;
- scene collection FinalsClipper (a copy of the current one); the game capture finds the
  game by its exe, since the game scrambles its window title;
- OBS starts with them and minimises to the tray instead of the taskbar.

No credentials are read or written: the WebSocket settings are left as they are.

usage: python tools/setup_obs.py [--rec-path D:/video] [--dry-run]
"""

from __future__ import annotations

import argparse
import configparser
import io
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

PROFILE = "FinalsClipper"
COLLECTION = "FinalsClipper"

RECORD_ENCODER = {
    "rate_control": "CQP",
    "cqp": 20,
    "keyint_sec": 1,
    "preset2": "p5",
    "profile": "high",
}

WINDOW_PRIORITY_EXE = 2  # game capture: "match title, otherwise find window of same executable"


def obs_running() -> bool:
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH"], capture_output=True, text=True
    ).stdout
    return "obs64.exe" in out.lower()


def read_ini(path: Path) -> configparser.ConfigParser:
    ini = configparser.ConfigParser(interpolation=None, strict=False)
    ini.optionxform = str  # type: ignore[assignment,method-assign]  # OBS keys are case-sensitive
    ini.read(path, encoding="utf-8-sig")
    return ini


def ini_text(ini: configparser.ConfigParser) -> str:
    buf = io.StringIO()
    ini.write(buf, space_around_delimiters=False)
    return buf.getvalue()


def set_values(ini: configparser.ConfigParser, section: str, values: dict[str, str]) -> None:
    if not ini.has_section(section):
        ini.add_section(section)
    for key, value in values.items():
        ini.set(section, key, value)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rec-path", default="D:/video", help="folder for recordings")
    parser.add_argument("--dry-run", action="store_true", help="show the changes, write nothing")
    args = parser.parse_args()

    root = Path(os.environ["APPDATA"]) / "obs-studio"
    user_ini_path = root / "user.ini"
    if not user_ini_path.is_file():
        print(f"no {user_ini_path}: start OBS once and close it, then run this again")
        return 1
    if obs_running() and not args.dry_run:
        print("OBS is running: close it (File -> Exit, not just the window), then run this again")
        return 1

    user_ini = read_ini(user_ini_path)
    src_profile = user_ini.get("Basic", "ProfileDir", fallback="Untitled")
    src_scenes = user_ini.get("Basic", "SceneCollectionFile", fallback="Untitled.json")
    profiles, scenes = root / "basic" / "profiles", root / "basic" / "scenes"
    src_profile_dir, src_scene_file = profiles / src_profile, scenes / src_scenes
    if not (src_profile_dir / "basic.ini").is_file() or not src_scene_file.is_file():
        print(f"current profile or scene collection not found: {src_profile_dir}, {src_scene_file}")
        return 1
    rec_path = Path(args.rec_path)

    # --- profile ---
    basic = read_ini(src_profile_dir / "basic.ini")
    set_values(basic, "General", {"Name": PROFILE})
    set_values(basic, "Output", {"Mode": "Advanced"})
    set_values(
        basic,
        "AdvOut",
        {
            "RecType": "Standard",
            "RecFilePath": rec_path.as_posix(),
            "RecFormat2": "mkv",
            "RecEncoder": "obs_nvenc_h264_tex",
            "RecUseRescale": "false",
            "RecTracks": "1",
            "RecRB": "true",
            "RecRBTime": "90",
            "RecRBSize": "1500",
        },
    )
    set_values(basic, "Video", {"AutoRemux": "false"})

    # --- scene collection ---
    scenes_json = json.loads(src_scene_file.read_text(encoding="utf-8-sig"))
    scenes_json["name"] = COLLECTION
    captures = [s for s in scenes_json.get("sources", []) if s.get("id") == "game_capture"]
    for source in captures:
        source.setdefault("settings", {})["priority"] = WINDOW_PRIORITY_EXE

    # --- startup and tray ---
    set_values(
        user_ini,
        "Basic",
        {
            "Profile": PROFILE,
            "ProfileDir": PROFILE,
            "SceneCollection": COLLECTION,
            "SceneCollectionFile": f"{COLLECTION}.json",
        },
    )
    set_values(user_ini, "BasicWindow", {"SysTrayEnabled": "true", "SysTrayMinimizeToTray": "true"})

    print(f"OBS settings: {root}")
    print(f"  profile     {src_profile} -> {PROFILE}: advanced output, mkv into {rec_path},")
    print("              NVENC H.264 CQP 20, keyframe every 1 s, preset p5, no auto-remux,")
    print("              Replay Buffer 90 s / 1500 MB")
    print(f"  scenes      {src_scenes} -> {COLLECTION}.json, game captures by exe: {len(captures)}")
    print("  start-up    with them; minimise to the tray")
    if not captures:
        print("  warning: the scene collection has no Game Capture source; add one in OBS")
    if args.dry_run:
        print("dry run: nothing written")
        return 0

    rec_path.mkdir(parents=True, exist_ok=True)
    backup = root / f"finals-clipper-backup-{datetime.now():%Y%m%d-%H%M%S}"
    backup.mkdir()
    shutil.copy2(user_ini_path, backup / "user.ini")
    shutil.copytree(root / "basic", backup / "basic")

    target = profiles / PROFILE
    if target != src_profile_dir:
        target.mkdir(parents=True, exist_ok=True)
        for f in src_profile_dir.iterdir():
            if f.is_file():
                shutil.copy2(f, target / f.name)
    (target / "basic.ini").write_text(ini_text(basic), encoding="utf-8-sig")
    (target / "recordEncoder.json").write_text(json.dumps(RECORD_ENCODER), encoding="utf-8")
    (scenes / f"{COLLECTION}.json").write_text(
        json.dumps(scenes_json, ensure_ascii=False, indent=4), encoding="utf-8"
    )
    user_ini_path.write_text(ini_text(user_ini), encoding="utf-8-sig")
    print(f"done; backup: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
