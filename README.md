# Finals Clipper

Passive auto-clipper for The Finals. OBS (launched hidden) records the play session; after
the game the clipper finds eliminations and other events in the recording, cuts and scores
clips with ffmpeg and deletes the source. A live mode on top of OBS's replay buffer comes later.

It never touches the game process: screen capture only, the same way OBS works.
See [docs/plan.md](docs/plan.md) for the design and the phases.

## Development

Requirements: Python 3.12 (via pyenv) and [uv](https://docs.astral.sh/uv/).

```powershell
uv sync                  # create .venv and install dependencies
uv run pytest            # tests
uv run ruff check        # lint
uv run ruff format       # format
uv run mypy              # type check (strict)
uv run finals-clipper --check   # validate config.toml and print a summary
```

## Status

- [x] Project skeleton, config (`config.py`, `config.toml`)
- [x] Event engine: debounce, rising edge, cooldown (`engine.py`)
- [x] Live-mode clip scheduling, multikill merge, naming and filing (`clips.py`)
- [ ] Phase 1: check that the elimination popup can be detected at all
- [ ] Phase 2: calibration, player-state detector, offline evaluation
- [ ] Phase 3: session mode (record the session, cut and score clips after the game)
- [ ] Phase 5: live mode (replay buffer)
