"""Command-line entry point: `uv run finals-clipper <command>`.

Commands:
  check       validate config.toml and print a summary
  calibrate   cut a template and its search region from a recording or a screenshot
  review      find candidate events in a recording and confirm them in the browser
  eval        replay reviewed recordings under many detector settings and compare
  process     cut scored clips (with a JSON sidecar each) out of a recording
  prune       delete old low-scoring clips
  ui          status page: game, capture, live detector, OBS, clips
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

from finals_clipper.config import AppConfig, ConfigError, Roi, load_config
from finals_clipper.events import EventType


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="finals-clipper", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--config", type=Path, default=Path("config.toml"), help="config.toml")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="validate the config and print a summary")

    cal = sub.add_parser("calibrate", help="cut a template and its search region (ROI)")
    cal.add_argument("source", type=Path, help="recording (.mkv/.mp4) or screenshot (.png/.jpg)")
    cal.add_argument("--at", help="moment in the video where the popup is visible, e.g. 10:21")
    cal.add_argument("--event", type=EventType, default=EventType.ELIMINATION)
    cal.add_argument("--out", type=Path, help="template file (default: templates/<event>.png)")

    rev = sub.add_parser("review", help="find candidates in a recording and review them")
    rev.add_argument("video", type=Path)
    rev.add_argument("--event", type=EventType, default=EventType.ELIMINATION)
    rev.add_argument("--rescan", action="store_true", help="scan again (old answers are backed up)")
    rev.add_argument("--template", type=Path, action="append", help="override config templates")
    rev.add_argument("--roi", help="override config ROI: x,y,w,h in screen fractions")
    rev.add_argument("--threshold", type=float, help="candidate threshold (default: uncertain_low)")
    rev.add_argument("--fps", type=float, default=30.0, help="frames analysed per second")
    rev.add_argument("--pre", type=float, default=8.0, help="seconds shown before an event")
    rev.add_argument("--post", type=float, default=4.0, help="seconds shown after an event")
    rev.add_argument("--hwaccel", help="ffmpeg hardware decoding, e.g. cuda")
    rev.add_argument("--port", type=int, default=0, help="local port (default: any free port)")
    rev.add_argument("--no-browser", action="store_true", help="do not open the browser")

    ev = sub.add_parser(
        "eval", help="compare detector settings with reviewed recordings (threshold, cooldown)"
    )
    ev.add_argument(
        "paths", nargs="+", type=Path, help="review folders, or recordings (all their reviews)"
    )
    ev.add_argument("--event", type=EventType, help="only this event kind")
    ev.add_argument("--show", type=int, default=8, help="how many of the best settings to list")

    proc = sub.add_parser("process", help="cut scored clips out of a recording")
    proc.add_argument("video", type=Path)
    proc.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    proc.add_argument(
        "--event", type=EventType, action="append", help="only these event types (repeatable)"
    )
    proc.add_argument("--fps", type=float, help="frames analysed per second (default: capture.fps)")
    proc.add_argument("--hwaccel", help="ffmpeg hardware decoding, e.g. cuda")
    proc.add_argument("--dry-run", action="store_true", help="list the clips, cut nothing")

    ui = sub.add_parser("ui", help="status page: game, capture, detector, OBS, clips")
    ui.add_argument(
        "--video", type=Path, help="feed the live detector from a recording instead of the screen"
    )
    ui.add_argument("--start", help="where to start the recording, e.g. 6:20")
    ui.add_argument("--fps", type=float, default=10.0, help="frames analysed per second")
    ui.add_argument("--hwaccel", help="ffmpeg hardware decoding for --video, e.g. cuda")
    ui.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    ui.add_argument("--port", type=int, default=0, help="local port (default: any free port)")
    ui.add_argument("--no-browser", action="store_true", help="do not open the browser")

    pr = sub.add_parser("prune", help="delete old low-scoring clips (scoring.keep_*)")
    pr.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    pr.add_argument("--dry-run", action="store_true", help="list what would be deleted")

    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            config = load_config(args.config)
            print(summary(config))
            return 0
        if args.command == "calibrate":
            return cmd_calibrate(args)
        if args.command == "eval":
            return cmd_eval(args)
        if args.command == "process":
            return cmd_process(args)
        if args.command == "prune":
            return cmd_prune(args)
        if args.command == "ui":
            return cmd_ui(args)
        return cmd_review(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_calibrate(args: argparse.Namespace) -> int:
    from finals_clipper.calibrate import CalibrationCancelledError, calibrate, parse_time, roi_toml

    out: Path = args.out or Path("templates") / f"{args.event.value}.png"
    at_s = parse_time(args.at) if args.at else None
    try:
        roi = calibrate(args.source, at_s, out, args.event.value)
    except CalibrationCancelledError:
        print("cancelled")
        return 1
    print(f"\ntemplate saved: {out}\n\nPut this into config.toml:\n")
    print(roi_toml(args.event.value, roi))
    print(f'[detection.{args.event.value}]\ntemplates = ["{out.as_posix()}"]')
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    from finals_clipper.media import MediaError
    from finals_clipper.review.scan import ScanOptions, scan_video
    from finals_clipper.review.server import serve
    from finals_clipper.review.store import (
        SESSION_FILE,
        ReviewSession,
        carry_over,
        review_dir_for,
    )

    video: Path = args.video.resolve()
    if not video.is_file():
        raise ValueError(f"video not found: {video}")
    review_dir = review_dir_for(video, args.event)
    session_file = review_dir / SESSION_FILE

    if session_file.exists() and not args.rescan:
        existing = ReviewSession.load(session_file)
        if Path(existing.video.path) != video:
            raise ValueError(f"{session_file} belongs to {existing.video.path}; use --rescan")
        print(f"resuming review in {review_dir}", flush=True)
    else:
        previous: ReviewSession | None = None
        if session_file.exists():
            previous = ReviewSession.load(session_file)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = session_file.with_name(f"review.{stamp}.json")
            session_file.replace(backup)
            print(f"previous answers backed up to {backup.name}")
        config = load_config(args.config)
        options = ScanOptions.from_config(
            config,
            args.event,
            roi=parse_roi(args.roi) if args.roi else None,
            templates=args.template,
            candidate_threshold=args.threshold,
            fps=args.fps,
            pre_roll_s=args.pre,
            post_roll_s=args.post,
            hwaccel=args.hwaccel,
        )
        try:
            session = scan_video(video, review_dir, options, progress=ProgressPrinter())
        except MediaError as exc:
            raise ValueError(str(exc)) from exc
        print(f"\n{len(session.candidates)} candidates; review files in {review_dir}", flush=True)
        if previous is not None and Path(previous.video.path) == video:
            result = carry_over(previous, session)
            session.save(session_file)
            print(
                f"answers carried over to {len(result.carried)} fragments; "
                f"{len(result.fresh)} to review"
                + (f": {', '.join(f'#{i}' for i in result.fresh)}" if result.fresh else ""),
                flush=True,
            )
            if result.lost:
                print(
                    "answered fragments with real events that no new fragment covers "
                    f"(old ids): {', '.join(f'#{i}' for i in result.lost)}",
                    flush=True,
                )

    serve(review_dir, port=args.port, open_browser=not args.no_browser)
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    from finals_clipper.evaluate import find_reviews, report

    try:
        config: AppConfig | None = load_config(args.config)
    except ConfigError as exc:
        print(f"warning: config not used ({exc})", file=sys.stderr)
        config = None
    grouped = find_reviews(args.paths, args.event)
    print("\n\n".join(report(reviews, config, show=args.show) for reviews in grouped.values()))
    return 0


def cmd_process(args: argparse.Namespace) -> int:
    from finals_clipper.media import MediaError
    from finals_clipper.process import process_recording

    video: Path = args.video.resolve()
    if not video.is_file():
        raise ValueError(f"video not found: {video}")
    config = load_config(args.config)
    out: Path = (args.out.resolve() if args.out else None) or config.clip.output_dir
    try:
        result = process_recording(
            video,
            config,
            output_dir=out,
            kinds=args.event,
            fps=args.fps,
            hwaccel=args.hwaccel,
            dry_run=args.dry_run,
            progress=ProgressPrinter(),
        )
    except MediaError as exc:
        raise ValueError(str(exc)) from exc
    print()
    counts: dict[str, int] = {}
    for e in result.events:
        counts[e.kind.value] = counts.get(e.kind.value, 0) + 1
    found = ", ".join(f"{n} {kind}" for kind, n in counts.items()) or "no events"
    print(f"{found}; {len(result.clips)} clips -> {out}")
    for c in result.clips:
        events = " ".join(f"{e.kind.label}@{_clock(e.at.mono)}" for e in c.planned.events)
        where = "dry run" if args.dry_run else ("already cut" if c.skipped else "")
        name = c.path.name if c.path else ""
        print(
            f"  {_clock(c.planned.start_s)}-{_clock(c.planned.end_s)}  score {c.score:>3}  "
            f"{events:<40} {name}{where}"
        )
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    from finals_clipper.calibrate import parse_time
    from finals_clipper.capture import ScreenSource
    from finals_clipper.ui.live import FrameSource, LiveDetector, VideoFileSource
    from finals_clipper.ui.server import StatusApp, serve

    config_path: Path = args.config.resolve()
    live = None
    try:
        config: AppConfig | None = load_config(config_path)
    except ConfigError as exc:
        print(f"warning: no live detector until the config is fixed ({exc})", file=sys.stderr)
        config = None
    if config is not None:
        source: FrameSource
        if args.video:
            video: Path = args.video.resolve()
            if not video.is_file():
                raise ValueError(f"video not found: {video}")
            source = VideoFileSource(
                video,
                fps=args.fps,
                start_s=parse_time(args.start) if args.start else 0.0,
                hwaccel=args.hwaccel,
            )
        else:
            source = ScreenSource(config.game.process_name, fps=args.fps)
        live = LiveDetector(config, source)
    app = StatusApp(config_path, live, output_dir=args.out.resolve() if args.out else None)
    serve(app, port=args.port, open_browser=not args.no_browser)
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    from finals_clipper.process import prune

    config = load_config(args.config)
    out: Path = (args.out.resolve() if args.out else None) or config.clip.output_dir
    keep = config.scoring
    removed = prune(
        out,
        keep_min_score=keep.keep_min_score,
        keep_low_days=keep.keep_low_days,
        now=datetime.now(),
        dry_run=args.dry_run,
    )
    verb = "would delete" if args.dry_run else "deleted"
    print(
        f"{verb} {len(removed)} clips scoring below {keep.keep_min_score:g} "
        f"older than {keep.keep_low_days:g} days"
    )
    for path in removed:
        print(f"  {path}")
    return 0


def parse_roi(text: str) -> Roi:
    try:
        x, y, w, h = (float(v) for v in text.split(","))
    except ValueError:
        raise ValueError(f"--roi expects x,y,w,h, got {text!r}") from None
    return Roi(x=x, y=y, w=w, h=h)


class ProgressPrinter:
    """One self-updating console line per stage."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._last_print = 0.0
        self._stage = ""

    def __call__(self, stage: str, done: float, total: float) -> None:
        now = time.monotonic()
        if stage != self._stage:
            if self._stage:
                print()
            self._stage, self._started = stage, now
        if now - self._last_print < 0.25 and done < total:
            return
        self._last_print = now
        if stage == "scan":
            speed = done / max(now - self._started, 1e-6)
            pct = 100 * done / total if total else 0
            line = f"scanning {_clock(done)} / {_clock(total)} ({pct:3.0f}%), {speed:.0f}x realtime"
        else:
            line = f"cutting {int(done)}/{int(total)}"
        print(f"\r{line:<70}", end="", flush=True)


def _clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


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
    keep = config.scoring
    lines += [
        f"clips:     {clip.output_dir} (pre-roll {clip.pre_roll_s} s, post-roll "
        f"{clip.post_roll_s} s, max extension {clip.max_extension_s} s)",
        f"scoring:   keep clips below {keep.keep_min_score:g} for {keep.keep_low_days:g} days",
        f"obs:       ws://{config.obs.host}:{config.obs.port}, password "
        f"{'set' if config.obs.password() else 'NOT set'} (env {config.obs.password_env})",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
