"""Command-line entry point: `uv run finals-clipper` or `uv run python -m finals_clipper`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from finals_clipper.config import AppConfig, ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="finals-clipper", description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=Path("config.toml"), help="path to config.toml"
    )
    parser.add_argument(
        "--check", action="store_true", help="validate the config, print a summary and exit"
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(summary(config))
    if args.check:
        return 0
    print("live mode is not implemented yet (phase 3); use --check", file=sys.stderr)
    return 1


def summary(config: AppConfig) -> str:
    game = config.game
    lines = [
        f"game:      {game.process_name} (foreground only: {game.require_foreground})",
        f"capture:   {config.capture.fps} fps",
    ]
    for kind, rule in config.detection.items():
        missing = [t.name for t in rule.templates if not t.exists()]
        status = f"missing templates: {', '.join(missing)}" if missing else "templates ok"
        lines.append(
            f"detect:    {kind.value}: threshold {rule.threshold}, "
            f"{rule.consecutive_frames} frames, cooldown {rule.cooldown_s} s; {status}"
        )
    clip = config.clip
    lines += [
        f"clips:     {clip.output_dir} (post-roll {clip.post_roll_s} s, "
        f"max extension {clip.max_extension_s} s)",
        f"obs:       ws://{config.obs.host}:{config.obs.port}, password "
        f"{'set' if config.obs.password() else 'NOT set'} (env {config.obs.password_env})",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
