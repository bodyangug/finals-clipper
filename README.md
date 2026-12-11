# Finals Clipper

Passive auto-clipper for The Finals. It watches a small part of the screen, recognises
eliminations (and later other events) and tells OBS to save its replay buffer, so clips
appear without pressing anything. OBS is launched hidden and closed by the clipper.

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
- [x] Clip scheduling, multikill merge, naming and filing (`clips.py`)
- [ ] Calibration and offline evaluation tools (phase 1)
- [ ] Live capture, OBS client and launcher (phase 3)
