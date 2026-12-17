# Finals Clipper

Passive auto-clipper for The Finals. During a match a replay buffer runs (OBS's, or the
app's own built-in recording, no OBS needed); the app watches the screen for your
eliminations, assists and revives and saves each one (chained with the ones right after it)
as a short clip. Clips are scored, named after what is in them, re-encoded smaller between
matches and after the game, and shown in a local page where they can be watched, renamed,
shared to Discord, and copied or deleted several at a time.

It never touches the game process: screen capture only, the same way OBS works. Nothing is
sent anywhere. See [docs/plan.md](docs/plan.md) for the design and how the detector was
tuned, and [CHANGELOG.md](CHANGELOG.md) for what is in a release.

## For players

Download `FinalsClipper-<version>.zip`, unzip it anywhere and run `FinalsClipper.exe`; a
set-up wizard opens in the browser and sets the recording up. You need Windows 10/11 and
either OBS Studio 31 or newer, or, for the built-in recording, an NVIDIA graphics card
(the game's sound with it needs Windows 11). The player's guide (Russian and English) is
[packaging/README.txt](packaging/README.txt); it ships next to the exe.

## Building the exe

```powershell
uv sync
uv run python packaging/build.py --zip
```

It writes `dist/FinalsClipper/` (the exe, `_internal/`, `ffmpeg/`, the guide and
`THIRD-PARTY-NOTICES.txt`) and `dist/FinalsClipper-<version>.zip`. ffmpeg is an LGPL build
with shared libraries, downloaded once into `packaging/ffmpeg` and checked against a pinned
SHA-256. The exe keeps the user's config, logs and scans in `%APPDATA%\Finals Clipper`
(`FINALS_CLIPPER_HOME` overrides it) and makes a config from `default_config.toml` on its
first start.

## Running from source

Requirements: Python 3.12 (via pyenv), [uv](https://docs.astral.sh/uv/), ffmpeg and ffprobe
on PATH (or the bundled ones in `packaging/ffmpeg`).

```powershell
uv sync
uv run finals-clipper tray       # the app, in the notification area
uv run finals-clipper ui         # the same with its page opened
```

From the project folder a `config.toml` there is used; otherwise the one in the user's
folder. OBS is set up from the wizard (`/welcome`) or Settings → OBS: the app writes its
own `FinalsClipper` profile and scene collection (game capture by exe, replay buffer 90 s,
a keyframe every 2 s so clips cut cleanly, NVENC/AMF/QSV by the GPU), turns the
WebSocket server on with a generated password and keeps that password only in the user
environment variable `OBS_WS_PASSWORD`. OBS must be closed while it does that; the files it
changes are backed up first.

**Without OBS (experimental).** With `[session] recorder = "builtin"` (Settings → Session →
"What captures the game") the app captures the game itself: ffmpeg takes the game's window
through Windows' own capture (Windows.Graphics.Capture: nothing goes into the game),
encodes it on an NVIDIA GPU (`[builtin]`: HEVC cq 23, 60 fps) into a rolling buffer of
one-second pieces on disk (`.buffer` in the clips folder), and the game's sound only through
Windows' process loopback (not Discord, not the microphone). A save joins the last 90 s
of pieces into one file (remuxed to MP4, so a clip's picture and sound start together), and
the clips are cut out of it as out of OBS's. The buffer goes to the disk a little at a time
instead of 1.5 GB at once on each save; the save key ([obs] save_hotkey) is read by the app
while the game is in front. Needs ffmpeg 8+ (bundled) and an NVIDIA GPU; the game-only
sound needs Windows 11 (process loopback), elsewhere the clips are silent. It can be picked
in the first-start wizard; Settings → "Built-in recording" holds codec, quality, fps and
sound.

How it is put together (`builtin_capture.py`, `process_audio.py`):
- Two ffmpeg processes on the same window: the recording (picture kept on the GPU from the
  capture to NVENC, sound from the app on stdin) and the detector's frames (2 a second,
  copied to the CPU and scaled). One process for both froze the recording twice a second:
  the copy to the CPU held the whole filter graph up.
- The sound is queued between Windows and ffmpeg: ffmpeg reads its stdin in bursts, and
  Windows keeps only ~200 ms of a capture nobody reads. Gaps (the game quiet or gone) are
  filled with silence by the clock, so sound and picture stay together.
- The window is looked up every 3 s: the game's splash window gives way to its own, and a
  capture with no frame for 6 s starts again (a running match goes on; its saves stay,
  the pieces start over).
- Both processes go into a Windows job object: they end with the app however it ends.
- The recording runs at normal priority, the detector's below normal.

The sections below are the developer's tools: they need developer mode (Settings →
Developer mode) in the app, or the command line.

## Reviewing a recording

Three events are detected so far: **elimination** (the `ELIMINATED <name>` popup),
**assist** (`ASSIST <name>`) and **revive** (`REVIVE <name>`: you got a teammate back up).
`templates/` holds the bare words cut from 2560x1440 recordings; for another resolution or HUD scale cut new ones:

1. Cut a template from the recording itself, at a moment the popup is visible:

   ```powershell
   uv run finals-clipper calibrate "D:\Recordings\match.mkv" --at 10:21 --event assist
   ```

   Drag the search region first (with a margin: the popup line is centred, so the word
   moves with the length of the name), then the word itself. Paste the printed ROI and
   template path into `config.toml`.

2. Open the recordings dashboard:

   ```powershell
   uv run finals-clipper review
   uv run finals-clipper review "D:\Recordings\match.mkv"   # straight to one recording
   ```

   It shows the videos in `[review] recordings_dirs` (set by the OBS set-up to OBS's folder) as tiles
   with a preview frame (the surest kill once scanned, cached in `.cache/`): length, size,
   how far each is reviewed, and whether OBS is still writing it. **Scan** runs the
   detector over a recording in the background, one pass for every event kind, at a
   *lower* threshold than clipping uses (`uncertain_low`), so near misses show up too.
   Events whose popup appeared while the death bar was up are flagged "не ваш?".
   **Repair** (only for a recording OBS did not finish, e.g. it was killed) remuxes the file
   without re-encoding so the browser can seek in it; the original moves to `broken/`
   next to it, for you to delete.

   **Open** plays the whole recording with its moments on a timeline (kills on top, assists
   and revives below, with their score graphs). Keys: **Y** the count is right, **N** it is wrong (set the
   real count with **0–9**; 0 = nothing there), **S** not yours (spectating a teammate while
   dead), **M** / **A** / **V** a kill / an assist / a revive the tool missed at the current moment, anywhere in
   the recording, **←/→** previous/next moment, **J/L** −5/+5 s, **Backspace** clear.

   Answers are saved to `match.<event>.review/review.json` next to the video as you go.
   **Rescan** (after a config change) backs up the old answers and carries them over to
   every new moment that holds the same events; only the rest is left to review.
   `review <video> --event assist --roi ... --template ...` still scans one kind with
   overridden settings, for trying out a new template.

   **Нарезать клипы** appears under the video once every moment has an answer. It cuts the
   recording by your answers, not by the raw detector: **Y** as found, a corrected count with
   that many events, **N** with nothing and **S** with no clip, and every missed mark as an
   event of its own. Clips are planned, scored, named and cut like `process` does (no
   re-encoding, a sidecar JSON each) into `clip.output_dir`. Cutting again skips clips that are
   already there, and replaces a clip whose count your answers changed. The recording's
   clips are listed under the video and play in place. On the recordings page,
   **Нарезать размеченные** queues every fully reviewed recording at once, and filters show
   the recordings not reviewed yet, or reviewed but not cut.

3. Check the detector settings against the answers:

   ```powershell
   uv run finals-clipper eval "D:\Recordings\match.mkv" "D:\Recordings\other.mkv"
   ```

   It replays the saved scores of every reviewed recording under ~200 combinations of
   threshold, streak length and cooldown, and prints how the config does, the best
   settings, and the recommended one with its safe threshold range. It cannot judge the
   ROI or the templates: those need a rescan.

## Cutting clips from a recording

```powershell
uv run finals-clipper process "D:\Recordings\2026-12-11 16-20-05.mkv"
uv run finals-clipper process "D:\Recordings\match.mkv" --dry-run   # list, cut nothing
```

One pass over the video finds every configured event type; an event less than
`clip.merge_gap_s` (15 s) after the previous one joins its clip, so a chain of kills 10 s and
then 14 s apart is one clip with three kills, and clips whose
windows overlap are merged too, so no video ends up in two files. Each clip is
cut without re-encoding into `clip.output_dir/<date>/`, named by `clip.filename`
(`16-20-10_elim-x2_s30.mp4`), with a `.json` next to it: score, events and their times in
the clip and in the recording. A stream copy starts on a keyframe, so a clip may begin a
little before its planned start (at most the OBS keyframe interval, 2 s). Running the
command again skips the clips already cut.

Popups that appear while you are dead are not yours: on the death screen (killcam,
spectating a teammate, team wiped) the game shows the teammate you watch the same
ELIMINATED / ASSIST popups. The red bar across the bottom of the screen means you are dead
(told apart from a red floor by its straight top edge across the whole width), and an event whose popup appears while it is up is skipped; the command lists
those as "not yours". A kill made just before dying is kept: what counts is when its popup
appears. So is an assist credited after you died (a teammate finished an enemy you hurt):
your own popups have a yellow score row under them ("ASSIST | +100"), a teammate's have
none, and an event seen while dead counts when its row is there. Turn the whole check off
with `player_state.gate_while_dead = false`.

The score is `scoring.points` per event plus `scoring.multikill_bonus` for the number of
eliminations. `uv run finals-clipper prune` deletes clips scoring below `keep_min_score`
once they are `keep_low_days` old (`--dry-run` lists them first). With `keep_max_gb` set,
it also keeps all clips together under that size, deleting the lowest-scoring (and among
those the oldest) first. Session mode runs the same prune after every game.

## The app: status, recordings, clips

```powershell
uv run finals-clipper ui
uv run finals-clipper ui --video "D:\Recordings\match.mkv" --start 6:20   # rehearse on a recording
```

One local app (127.0.0.1 only, Russian or English by `[app] language`) with these tabs in
its top bar: **Обзор** (this page), **Клипы**, **Настройки**, **О программе**, and in developer
mode **Записи** (the recordings dashboard, see above; `finals-clipper review` opens the same
app there). **Клипы**: every clip in `clip.output_dir`, best or newest first, filtered by
multi-kills, kills, assists or revives, with a player (← → for the neighbouring clip, the
next one plays when a clip ends), its events to jump to, a link to its place in the
recording, and **Переименовать** / **Удалить** (also ✎ / 🗑 on a card under the mouse). A
renamed clip keeps its sidecar and shows its new name as its title; both wait while the clips
are being re-encoded, which rewrites them by name. **Настройки** edits the common settings of
`config.toml` as a form (session mode, clip length and name, re-encoding, how long clips and
recordings are kept, OBS) and the whole file as text for the rest; it writes into the file and
keeps its comments, saves nothing that would not load and keeps the previous file as
`config.toml.bak`. It also sets the OBS WebSocket password as your user environment variable
(`obs.password_env`; the clipper's files never hold it and the page never shows it back),
sets OBS up (profile, scenes, WebSocket), turns starting with Windows on or off, and
restarts the app so that saved settings take effect. On the recording pages the top bar keeps the game, OBS and detector lights in
view. The overview shows a traffic light per part:

- **Game**: is the game running (`Discovery-d.exe`; `Discovery.exe` is only its launcher), its window, image size, fullscreen or windowed,
  which monitor, whether it has focus, and how much the templates are scaled when the
  size differs from `capture.template_resolution`.
- **Capture**: the screen as the player sees it (DXGI Desktop Duplication, like OBS's
  display capture). It follows the game: its monitor, cut to the window's drawing area, so
  the search regions fit even in windowed mode; without the game, the primary monitor.
- **Detector**: the frame with the search regions, each event's score against its
  threshold over the last minute, the crop it looks at, and the events it fires. It shows
  whether you are alive or dead; events that appear while you are dead are struck out.
- **OBS**: installed, running, WebSocket reachable, and, over the WebSocket (protocol v5,
  password from `OBS_WS_PASSWORD`, never shown), its scene, whether it is recording and
  whether its game capture has a picture, i.e. **whether OBS captures the game**. A small
  frame of that capture is shown under the detector (developer mode). The overview only
  reads from OBS; the OBS set-up in Settings and the wizard is what changes it.
- **Session** (`[session] enabled`, on by default): waiting for the game, recording
  (for how long), cutting clips from the last recording, and the last few sessions.
- **Clips** (with a player), **config**.

The preview of your screen stays on this machine: the page only listens on 127.0.0.1 and
nothing is saved. `--video` feeds the detector from a recording at real speed instead.

### In the tray, starting with Windows

```powershell
uv run finals-clipper autostart on    # a shortcut in the Startup folder; off / status
uv run finals-clipper tray            # the same app, in the notification area
```

`tray` runs the app with no page opened: an icon in the notification area whose dot shows
what it does (grey: no game; blue: the game is on; red: a match is being clipped; orange:
look at the status page) and whose tooltip is the session's summary. Its menu opens the
overview, the clips (and the recordings in developer mode), the clip folder and the
settings, builds a problem report, turns **Запускать с Windows** on and off, and quits. The
Startup shortcut runs the exe (or `pythonw -m finals_clipper` from source) with `--config
<this config> tray`, so no console window opens at sign-in; `OBS_WS_PASSWORD` is a user
environment variable (the OBS set-up makes it), not one set in a terminal.

Only one app runs per user while session mode is on (`logs/app.lock`): starting a second
one (`ui`, `tray` or `session`) opens the first one's page instead, so two apps never fight
over OBS.

## Session mode: record every game, clips after it

It is on by default (`[session] enabled`; Settings → «Работать с игрой»); with
`mode = "record"` the app records whole matches instead of keeping a replay buffer. Keep
the app running (the exe, `finals-clipper tray`, or `finals-clipper session` for a console):

1. The game starts (seen for `start_after_s`): if OBS is not running, the clipper starts it
   minimised to the tray, with the `FinalsClipper` profile and scenes, detached from any
   console. An OBS you opened yourself is used as it is, and a recording you started
   yourself is left to you.
2. Only matches are recorded (`match_only = true`): every 2 s the clipper takes a screenshot
   of OBS's game capture and looks for the loadout key labels (Q 1 2 3 4) at the bottom
   right, which are on screen while you play and nowhere in the menus, lobby, round
   countdown, bracket or summary. Recording starts once they have been seen for
   `match_start_s`. While you are dead they are gone, but the red death bar is up (a team
   wipe kept it 80 s), and that keeps the recording going. It stops once neither has been
   seen for `match_end_s` (30 s; within a round neither was missing for more than 14 s over
   32 recordings), so each tournament round is its own recording, without the summary,
   bracket and loadout screens between rounds. With `match_only = false` the whole game is
   recorded.
3. A match ends, or the game exits (gone for `stop_after_s`, so the launcher hand-off does
   not count): the recording stops and its clips are cut on a background thread, like
   `process` does, then `prune` runs. The same pass is saved as the recording's scan, so
   its moments can be checked on the recordings page without scanning again. The cutting waits until the game has exited, since
   the scan would take the GPU from the next match (`process_during_game = true` cuts at
   once). The recording is kept (`delete_source = false`) so it
   can be reviewed.
4. `obs.process.close_delay_s` later the clipper closes the OBS it started, the way its
   close button would. A game started again before that keeps OBS.

If OBS stops writing mid-game (it crashed), what it wrote is processed and recording starts
again. If OBS crashed last time, it would ask about safe mode on its next start, a question
a hidden OBS cannot show: the clipper then does not start it and the status page says to
open OBS once yourself. Messages go to `logs/session.log`. The WebSocket password comes
from `OBS_WS_PASSWORD` (set by the OBS set-up); OBS answering slowly or once not at all is
asked again before the recording is given up.

### Live mode: clips from the replay buffer, no recording

With `[session] mode = "live"` nothing is recorded. While a match is on (the same HUD and
death-bar rule), OBS keeps its replay buffer (the last 90 s, set in the `FinalsClipper`
profile) and the app watches the screen at `capture.fps` with the same detector, the same
death-bar gate and the same score-row check for own events seen while dead (it waits ~1.5 s
for the row). While nobody watches the status page's preview, only the band of the screen
the detectors read (popups down to the death bar, about a third of it) is copied off the
GPU, and templates are matched at half size first, at full size only where something comes
close: about 7 ms per frame. An own event starts a clip and later ones join it as when cutting a recording
(each less than `merge_gap_s` after the previous), up to `live_chain_s` (40 s) after its first
event so it fits the buffer. Once nothing more can join (`merge_gap_s` after the last event)
the buffer is saved, the clip
window is cut out of the saved file without re-encoding (same name, score and sidecar as
clips cut from recordings) and the saved buffer is deleted. When the match ends, what still
waits is saved at once. If a saved buffer cannot be cut it is kept whole. `dry_run = true`
only logs the clips it would save. The status page's **Session** card shows the buffer and
the clips saved. Without recordings there is nothing to review: use `mode = "record"` for
that.

### Smaller clips

A clip is cut without re-encoding, so it keeps OBS's bitrate: ~150 Mbit/s at 1440p60, about
250 MB for 15 s. With `[clip.encode] codec = "auto"` (the default) each clip is re-encoded
on the GPU with the best encoder it has (AV1, else HEVC, else H.264, on NVENC, AMF or Quick
Sync) at constant quality `cq` (34): with AV1 ~6x smaller, VMAF 94 against the cut clip,
~7 s a clip. Without a GPU encoder clips stay as cut. It runs only while the game is closed, on the session's worker: after a session's
clips are cut, when the game exits (live mode clips) and at app start (clips left from
before); starting the game stops it between clips. A clip keeps its name and timeline;
its sidecar records `encoded` and `original_bytes`, so it is never encoded twice, and a
clip that would not get smaller is kept as cut. `finals-clipper compress [--dry-run]` does
the same by hand. `hevc_nvenc` and `h264_nvenc` are there too (H.264 plays everywhere but
is ~2x larger); `codec = "copy"` keeps clips as cut.

### Room for recordings

A recording takes ~1 GB a minute at 1440p. Once it has served, it goes (`[storage]`): a
recording that is scanned (session mode scans it while cutting) but has no answers in its
review is deleted `keep_days` (7) after it was made, together with its scan. With `max_gb`
set, the oldest such recordings also go while all recordings together are bigger than that.
Reviewed recordings are labelled data and unscanned ones may still need their clips, so
neither is ever deleted on its own; nor is one changed within the last hour. The clean-up
runs after each session's cutting, when the app starts, and with `finals-clipper prune`
(`--dry-run` lists first). On the recordings page a tile shows the day its recording goes
(answer one moment to keep it), the summary shows the space recordings take and what is
left, and a recording's page and tile have **Переименовать** and **Удалить запись** (its
review stays if it has answers). A renamed recording takes its scans and answers along, and
its clips keep their link to it.

## Development

```powershell
uv sync                  # create .venv and install dependencies
uv run pytest            # tests (the end-to-end test needs ffmpeg)
uv run ruff check        # lint
uv run ruff format       # format
uv run mypy              # type check (strict)
uv run finals-clipper check   # validate config.toml and print a summary
```

## Status

- [x] Detector: templates for eliminations, assists and revives (tuned at 1440p, scaled for
      other heights), death-bar
      and score-row checks for events seen while dead (`detectors/`, `engine.py`)
- [x] Review, `eval` and `calibrate` tools for tuning it against real matches
- [x] Record mode: OBS records each match, clips are cut after the game (`session.py`)
- [x] Live mode: clips from OBS's replay buffer during the match (`live_clip.py`), the default
- [x] Scoring, naming, GPU re-encoding and clean-up of clips and recordings
- [x] App: tray, local pages, settings, first-start wizard, OBS set-up, notifications,
      sharing, problem report, English interface, key overlay
- [x] Windows exe with ffmpeg (`packaging/`)
- [ ] Later: mouse movement on the key overlay, automatic HUD-scale calibration, updates
