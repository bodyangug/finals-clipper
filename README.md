# Finals Clipper

A passive auto-clipper for The Finals. During a match it keeps the last 90 seconds of the
game in a rolling buffer on disk and watches the screen for your eliminations, assists and
revives. Each one, chained with the ones right after it, is saved as a short clip. After the
match the clips are cut, scored and named after what is in them, and a local page lets you
watch, rename, share and delete them.

It is a Windows app in Python, with ffmpeg inside. The interface is in Russian and English.

**It never touches the game's process.** The picture comes from Windows' own screen and
window capture, the sound from Windows' process loopback. Nothing is injected, no memory is
read, nothing is drawn over the game and no input is sent to it. Nothing leaves the computer.

This is a fan project. It is not made, endorsed or supported by Embark Studios.

## What it does

- **Knows when a match is on.** The loadout key labels at the bottom right start a match; the
  labels or the red death bar keep it going. Menus, lobbies and brackets are not recorded.
- **Tells your events from your teammates'.** While you are dead the game shows the popups of
  the teammate you watch. Those are skipped, unless the popup carries your own yellow score
  row (an assist credited after you died is yours).
- **Chains events.** An event less than 15 s after the previous one joins its clip, for up to
  40 s from the clip's first event.
- **Saves on a key.** F8 (configurable) saves the last 30 s: a cashout, or something funny.
- **Shows the keys, if you want.** An optional overlay of the game keys and mouse buttons held
  during the clip. It is off by default, and the presses are kept only inside the clips.
- **Shares.** "For Discord" makes a copy under 10 MB and puts it on the clipboard. Several
  clips can be copied, shared or deleted at once.
- **Stays out of the way.** Encoding is done by the GPU's video encoder; during a match only
  the buffer is written, and clips are cut after it, at low priority.

## Requirements and limits

- Windows 11, or Windows 10 without sound in the clips (the game-only sound needs 11).
- An NVIDIA graphics card: the recording uses its encoder (NVENC).
- The detector reads the picture, so it depends on the HUD. Its templates were cut at
  2560x1440 and are scaled to other sizes; 1080p was checked on recordings only. Ultrawide
  screens and changed HUD scales are untested, and a HUD redesign needs new templates.
- Three events are detected: elimination, assist, revive. Cashouts are not.

## For players

Unzip `FinalsClipper-<version>.zip` anywhere and run `FinalsClipper.exe`. A set-up wizard
opens in the browser: pick a folder and a key, then play. The player's guide (Russian and
English) is [packaging/README.txt](packaging/README.txt); it ships next to the exe.
[CHANGELOG.md](CHANGELOG.md) says what is in a release.

## Running from source

Needs Python 3.12, [uv](https://docs.astral.sh/uv/), and ffmpeg and ffprobe 8 or newer on
PATH (or in `packaging/ffmpeg`, where the build script puts them).

```powershell
uv sync
uv run finals-clipper          # the app, in the notification area
uv run finals-clipper ui       # the same in a console, with its page opened
uv run finals-clipper --help   # the other commands
```

The settings are in `%APPDATA%\Finals Clipper\config.toml`, made on the first start; a
`config.toml` in the current folder wins. The Settings page edits the file and keeps its
comments. [default_config.toml](src/finals_clipper/default_config.toml) explains every value.

Checks:

```powershell
uv run ruff format --check src tests packaging
uv run ruff check
uv run mypy src tests
uv run pytest
```

## Building the exe

```powershell
uv run python packaging/build.py --zip
```

It writes `dist/FinalsClipper/` and `dist/FinalsClipper-<version>.zip`. ffmpeg is an LGPL
build with shared libraries, downloaded once into `packaging/ffmpeg` and checked against a
pinned SHA-256.

## How it works

```
the screen ── ScreenSource ── LiveDetector ── own events ──► LiveClipper ── clips + JSON
                                                                 ▲ saves
the game's window ── GameRecorder (ffmpeg, NVENC) ── 90 s buffer ┘
                        └─ small frames ── MatchHud ── SessionRunner: a match is on / over
```

All of it is in `src/finals_clipper/`.

- **`capture.py`** copies the game's part of the screen (DXGI Desktop Duplication, 30 fps).
  Unless somebody watches the preview, only the band the detector reads is copied.
- **`detectors/`**: `template.py` matches the popup's bare word (`ELIMINATED`, `ASSIST`,
  `REVIVE`) inside a search region, at half size first and at full size only where something
  comes close. `player_state.py` finds the death bar by its straight top edge and hue,
  `score_row.py` the player's own score row, `match_hud.py` the loadout labels.
- **`engine.py`** turns scores into events: two frames in a row over the threshold, then a
  cooldown of 3.6 s, so that one popup counts once and the next kill's popup is not lost.
- **`recorder.py`** runs ffmpeg on the game's window (Windows.Graphics.Capture), which keeps
  the picture on the GPU from the capture to the encoder, and writes one-second pieces
  (HEVC, 60 fps). A save joins the last 90 s of them into one MP4. A second small ffmpeg
  delivers two frames a second for `MatchHud`.
- **`process_audio.py`** takes the game's own sound: not Discord, music or the microphone.
  Gaps are filled with silence by the clock, so the sound stays with the picture.
- **`live_clip.py`** groups events into clips, saves the buffer once nothing more can join,
  and cuts the clips without re-encoding when the match is over. Each clip gets a sidecar
  JSON: its events and their times, its score, the held keys.
- **`session.py`** ties it to the game: waits for the process, follows its matches, restarts a
  capture that stopped, and tidies the clips once the game is closed.
- **`encode.py`** re-encodes a clip after the game only if its bitrate is high or the key
  overlay has to go into the video.
- **`web.py`** and **`ui/`** are the app's pages, served on 127.0.0.1 only.

Commands for the clip folder: `finals-clipper prune` deletes old low-scoring clips by
`[scoring] keep_*` (everything is kept by default), `finals-clipper compress` runs the
re-encoding by hand; both take `--dry-run`.

## Rights

The code is published for reading. There is no open-source licence: to use it or build on it,
please ask the author first (open an issue). Third-party software in the exe is listed in
[packaging/THIRD-PARTY-NOTICES.txt](packaging/THIRD-PARTY-NOTICES.txt). The Finals is a
trademark of Embark Studios.
