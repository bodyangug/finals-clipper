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
- [x] Phase 1 tools: `calibrate` and `review` (checked on synthetic video)
- [ ] Phase 1: run `review` on a real recording and decide whether templates are enough
- [ ] Phase 2: player-state detector, evaluation from `review.json`, working threshold
- [ ] Phase 3: session mode (record the session, cut and score clips after the game)
- [ ] Phase 5: live mode (replay buffer)
