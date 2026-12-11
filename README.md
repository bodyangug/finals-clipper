# Finals Clipper

Passive auto-clipper for The Finals. OBS (launched hidden) records the play session; after
the game the clipper finds eliminations and other events in the recording, cuts and scores
clips with ffmpeg and deletes the source. A live mode on top of OBS's replay buffer comes later.

It never touches the game process: screen capture only, the same way OBS works.
See [docs/plan.md](docs/plan.md) for the design and the phases.

Requirements: Python 3.12 (via pyenv), [uv](https://docs.astral.sh/uv/), ffmpeg and ffprobe
on PATH.

## Reviewing a recording

Two events are detected so far: **elimination** (the `ELIMINATED <name>` popup) and
**assist** (`ASSIST <name>`). `templates/` holds the bare words cut from a 2560x1440
recording; for another resolution or HUD scale cut new ones:

1. Cut a template from the recording itself, at a moment the popup is visible:

   ```powershell
   uv run finals-clipper calibrate "D:\Recordings\match.mkv" --at 10:21 --event assist
   ```

   Drag the search region first (with a margin: the popup line is centred, so the word
   moves with the length of the name), then the word itself. Paste the printed ROI and
   template path into `config.toml`.

2. Scan the recording for one event kind and review what was found:

   ```powershell
   uv run finals-clipper review "D:\Recordings\match.mkv" --event assist --hwaccel cuda
   ```

   The page opens in the browser: the score graph of the whole match with the candidates
   on it, and the video of the current candidate. Keys: **Y** the count is right,
   **N** it is wrong (set the real count with **0–9**; 0 = nothing there), **S** spectating
   a teammate while dead, **M** an event the tool missed at the current moment,
   **←/→** previous/next, **Backspace** clear.

   Answers are saved to `match.<event>.review/review.json` next to the video as you go.
   Running the command again resumes. `--rescan` scans again (after a config change),
   backs up the old answers and carries them over to every new fragment that holds the
   same events; only the rest is left to review.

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

One pass over the video finds every configured event type; events within
`max_extension_s` of each other become one clip (a multikill is one clip), and clips whose
windows overlap are merged too, so no video ends up in two files. Each clip is
cut without re-encoding into `clip.output_dir/<date>/`, named by `clip.filename`
(`16-20-10_elim-x2_s30.mp4`), with a `.json` next to it: score, events and their times in
the clip and in the recording. A stream copy starts on a keyframe, so a clip may begin a
little before its planned start (at most the OBS keyframe interval, 1 s). Running the
command again skips the clips already cut.

The score is `scoring.points` per event plus `scoring.multikill_bonus` for the number of
eliminations. `uv run finals-clipper prune` deletes clips scoring below `keep_min_score`
once they are `keep_low_days` old (`--dry-run` lists them first).

## Status page

```powershell
uv run finals-clipper ui
uv run finals-clipper ui --video "D:\Recordings\match.mkv" --start 6:20   # rehearse on a recording
```

A local page (127.0.0.1 only, read-only) with a traffic light per part:

- **Game**: is `Discovery.exe` running, its window, image size, fullscreen or windowed,
  which monitor, whether it has focus; warns when the size differs from
  `capture.template_resolution` (the templates need recalibrating then).
- **Capture**: the screen as the player sees it (DXGI Desktop Duplication, like OBS's
  display capture). It follows the game: its monitor, cut to the window's drawing area, so
  the search regions fit even in windowed mode; without the game, the primary monitor.
- **Detector**: the frame with the search regions, each event's score against its
  threshold over the last minute, the crop it looks at, and the events it fires.
- **OBS**, **clips** (with a player), **config**.

The preview of your screen stays on this machine: the page only listens on 127.0.0.1 and
nothing is saved. `--video` feeds the detector from a recording at real speed instead.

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

- [x] Project skeleton, config (`config.py`, `config.toml`)
- [x] Event engine: debounce, rising edge, cooldown (`engine.py`)
- [x] Live-mode clip scheduling, multikill merge, naming and filing (`clips.py`)
- [x] Phase 1 tools: `calibrate` and `review`
- [x] Phase 1: templates are enough on a real match (kills and assists, no OCR needed)
- [x] Phase 2: `eval` against reviewed recordings
- [ ] Phase 2: player-state detector (spectating), recordings of your own
- [x] Phase 3: `process` (cut, score, sidecar JSON) and `prune`
- [ ] Phase 3: OBS control and game watcher: record the session, process it after the game
- [ ] Phase 5: live mode (replay buffer)
