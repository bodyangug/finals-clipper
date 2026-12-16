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
import contextlib
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from finals_clipper.config import AppConfig, ConfigError, Roi, ensure_config, load_config
from finals_clipper.events import EventType
from finals_clipper.paths import default_config_path, frozen

if TYPE_CHECKING:
    from collections.abc import Callable

    from finals_clipper.media import VideoInfo
    from finals_clipper.ui.live import FrameSource
    from finals_clipper.ui.server import StatusApp

APP_LOCK = "app.lock"  # in the log folder: one app per user, and the running one's address


def _use_language(config: AppConfig | None) -> None:
    """The config's language for the pages, notifications and tray (auto: as Windows)."""
    from finals_clipper import i18n

    i18n.set_language(config.app.language if config else "auto")


def _utf8_output() -> None:
    """Print Cyrillic paths and texts whatever the console's code page (the exe ignores
    PYTHONIOENCODING): a redirected or old console would fail on the first one."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    parser = argparse.ArgumentParser(
        prog="finals-clipper", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="config.toml (default: the one in this folder when run from the project, "
        "else %%APPDATA%%\\Finals Clipper\\config.toml, made on the first start)",
    )
    sub = parser.add_subparsers(dest="command")  # none: the tray app (the exe's double click)

    sub.add_parser("check", help="validate the config and print a summary")

    cal = sub.add_parser("calibrate", help="cut a template and its search region (ROI)")
    cal.add_argument("source", type=Path, help="recording (.mkv/.mp4) or screenshot (.png/.jpg)")
    cal.add_argument("--at", help="moment in the video where the popup is visible, e.g. 10:21")
    cal.add_argument("--event", type=EventType, default=EventType.ELIMINATION)
    cal.add_argument("--out", type=Path, help="template file (default: templates/<event>.png)")

    rev = sub.add_parser(
        "review",
        help="the app, opened on the recordings: scan one, walk its moments, correct marks",
    )
    rev.add_argument(
        "video", type=Path, nargs="?", help="open this recording (scanned first if needed)"
    )
    rev.add_argument("--rescan", action="store_true", help="scan again (old answers are kept)")
    rev.add_argument(
        "--event", type=EventType, help="scan only this kind, with the overrides below"
    )
    rev.add_argument("--template", type=Path, action="append", help="override config templates")
    rev.add_argument("--roi", help="override config ROI: x,y,w,h in screen fractions")
    rev.add_argument("--threshold", type=float, help="candidate threshold (default: uncertain_low)")
    rev.add_argument("--fps", type=float, help="frames analysed per second (default: review.fps)")
    rev.add_argument("--pre", type=float, default=8.0, help="seconds shown before an event")
    rev.add_argument("--post", type=float, default=4.0, help="seconds shown after an event")
    rev.add_argument("--hwaccel", help="ffmpeg hardware decoding (default: review.hwaccel)")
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

    sub.add_parser("tray", help="the app in the notification area, no console (autostart runs it)")
    auto = sub.add_parser("autostart", help="start the app (in the tray) with Windows")
    auto.add_argument("action", choices=["on", "off", "status"], nargs="?", default="status")

    ui = sub.add_parser(
        "ui", help="the app: status (game, OBS, capture, detector, clips) and recordings"
    )
    ui.add_argument(
        "--video", type=Path, help="feed the live detector from a recording instead of the screen"
    )
    ui.add_argument("--start", help="where to start the recording, e.g. 6:20")
    ui.add_argument(
        "--fps",
        type=float,
        help="frames analysed per second (default: capture.fps in live mode, otherwise 10)",
    )
    ui.add_argument("--hwaccel", help="ffmpeg hardware decoding for --video, e.g. cuda")
    ui.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    ui.add_argument("--port", type=int, default=0, help="local port (default: any free port)")
    ui.add_argument("--no-browser", action="store_true", help="do not open the browser")
    ui.add_argument(
        "--no-session", action="store_true", help="do not record game sessions ([session])"
    )

    ses = sub.add_parser(
        "session", help="record game sessions with OBS and cut clips after each, no page"
    )
    ses.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")

    pr = sub.add_parser(
        "prune", help="delete old low-scoring clips and keep the folder in size (scoring.keep_*)"
    )
    pr.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    pr.add_argument("--dry-run", action="store_true", help="list what would be deleted")

    comp = sub.add_parser(
        "compress",
        help="re-encode the clips not re-encoded yet ([clip.encode]); the app does it too",
    )
    comp.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    comp.add_argument("--dry-run", action="store_true", help="count them, encode nothing")

    args = parser.parse_args(argv)
    args.command = args.command or "tray"
    args.first_run = False
    if args.config is None:
        args.config = default_config_path()
        args.first_run = ensure_config(args.config)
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
        if args.command == "compress":
            return cmd_compress(args)
        if args.command == "ui":
            return cmd_ui(args)
        if args.command == "tray":
            return cmd_tray(args)
        if args.command == "autostart":
            return cmd_autostart(args)
        if args.command == "session":
            return cmd_session(args)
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
    from finals_clipper.review.library import scan_recording
    from finals_clipper.review.scan import ScanOptions, scan_video
    from finals_clipper.review.store import SESSION_FILE, ReviewSession, carry_over, review_dir_for
    from finals_clipper.web import recording_path

    config = load_config(args.config)
    if args.fps is not None or args.hwaccel is not None:
        review = config.review.model_copy(
            update={
                "fps": args.fps if args.fps is not None else config.review.fps,
                "hwaccel": args.hwaccel if args.hwaccel is not None else config.review.hwaccel,
            }
        )
        config = config.model_copy(update={"review": review})
    dirs = list(config.review.recordings_dirs)
    open_key: str | None = None

    if args.video is not None:
        video: Path = args.video.resolve()
        if not video.is_file():
            raise ValueError(f"video not found: {video}")
        if video.parent not in [d.resolve() for d in dirs]:
            dirs.append(video.parent)
        folder = [d.resolve() for d in dirs].index(video.parent)
        open_key = f"{folder}/{video.name}"
        overrides = args.event or args.template or args.roi or args.threshold is not None
        try:
            if overrides:
                event = args.event or EventType.ELIMINATION
                options = ScanOptions.from_config(
                    config,
                    event,
                    roi=parse_roi(args.roi) if args.roi else None,
                    templates=args.template,
                    candidate_threshold=args.threshold,
                    fps=config.review.fps,
                    pre_roll_s=args.pre,
                    post_roll_s=args.post,
                    hwaccel=config.review.hwaccel,
                )
                session_file = review_dir_for(video, event) / SESSION_FILE
                previous = ReviewSession.load(session_file) if session_file.exists() else None
                if previous is None or args.rescan:
                    if previous is not None:
                        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                        session_file.replace(session_file.with_name(f"review.{stamp}.json"))
                    session = scan_video(
                        video, session_file.parent, options, progress=ProgressPrinter()
                    )
                    if previous is not None and Path(previous.video.path) == video:
                        carry_over(previous, session)
                        session.save(session_file)
                    print(f"\n{len(session.candidates)} {event.value} candidates", flush=True)
            else:
                scanned = all(
                    (review_dir_for(video, kind) / SESSION_FILE).exists()
                    for kind in config.detection
                )
                if args.rescan or not scanned:
                    sessions = scan_recording(video, config, progress=ProgressPrinter())
                    found = ", ".join(f"{len(s.candidates)} {k.value}" for k, s in sessions.items())
                    print(f"\ncandidates: {found}", flush=True)
        except MediaError as exc:
            raise ValueError(str(exc)) from exc

    run_app(
        args.config.resolve(),
        config,
        dirs=dirs,
        port=args.port,
        open_browser=not args.no_browser,
        open_path=recording_path(open_key) if open_key else "/records",
    )
    return 0


def run_app(
    config_path: Path,
    config: AppConfig | None,
    *,
    dirs: list[Path] | None = None,
    source: FrameSource | None = None,
    out: Path | None = None,
    port: int = 0,
    open_browser: bool = True,
    open_path: str = "/",
    session: bool = True,
    foreground: Callable[[str, StatusApp], None] | None = None,
    restartable: bool = False,
) -> int:
    """The app: status page, recordings dashboard and recording pages on one local server.

    The live detector watches the game's window (or `source`) while the app runs. With
    session mode on, only one app runs per user: a second start opens the first one's page.
    `foreground(base, status)` holds the main thread instead of the server (the tray).
    """
    from finals_clipper.capture import ScreenSource
    from finals_clipper.review.library import Library
    from finals_clipper.review.server import LibraryApp
    from finals_clipper.ui.live import LiveDetector
    from finals_clipper.ui.server import StatusApp
    from finals_clipper.web import serve

    live = None
    library_config: Callable[[], AppConfig]
    if config is not None:
        # Live mode clips from this detector: it needs the frame rate the rules are tuned to.
        live_mode = config.session.enabled and session and config.session.mode == "live"
        fps = float(config.capture.fps) if live_mode else 10.0
        live = LiveDetector(config, source or ScreenSource(config.game.process_names, fps=fps))
        folders = config.review.recordings_dirs if dirs is None else dirs
        library = Library(
            [d.resolve() for d in folders],
            lambda: config,
            cache_dir=config.review.cache_dir,
            output_dir=out,
        )
    else:

        def library_config() -> AppConfig:
            raise ConfigError("config.toml has errors: see the status page")

        library = Library([], library_config)
    runner = None
    lock = None
    if config is not None and config.session.enabled and session:
        import threading
        from datetime import datetime

        from finals_clipper.filelock import FileLock
        from finals_clipper.session import SessionRunner, clean_up_recordings, setup_logging

        # Two apps would fight over OBS and the game: the second one shows the first.
        lock = FileLock(config.session.log_file.parent / APP_LOCK)
        if not lock.acquire():
            other = lock.read().strip()
            print(f"Finals Clipper is already running: {other or 'its address is not known'}")
            if other.startswith("http") and (open_browser or foreground is not None):
                import webbrowser

                webbrowser.open(other + open_path)
            return 1
        setup_logging(config.session.log_file)
        runner = SessionRunner.from_config(config, output_dir=out)
        if runner.clipper is not None and live is not None:
            live.add_listener(runner.clipper.on_event)
        runner.processor.submit_encode()  # clips left from before (skipped in a game: its exit)
        # Old recordings from earlier sessions: a scan of the folders, off the start-up path.
        threading.Thread(
            target=clean_up_recordings,
            args=(config, datetime.now()),
            name="clean-up",
            daemon=True,
        ).start()
    status = StatusApp(config_path, live, output_dir=out, session=runner)
    status.can_restart = restartable
    if runner is not None:
        runner.before_obs_close = lambda: status.obs.hold(30.0)
    try:
        serve(
            LibraryApp(library),
            status,
            port=port,
            open_browser=open_browser,
            open_path=open_path,
            on_ready=(lambda base: lock.write(base)) if lock is not None else None,
            foreground=(lambda base: foreground(base, status)) if foreground else None,
        )
    finally:
        if lock is not None:
            lock.release()
    if status.restart_requested:
        relaunch(windowless=foreground is not None, port=status.port)
    return 0


def relaunch(*, windowless: bool, port: int = 0) -> None:
    """Start this app again, with the same arguments, once this one has let go (settings).

    The tray app comes back without a console (pythonw); the console app in a console of its
    own, since this one's ends with this process.
    """
    import subprocess

    from finals_clipper.web import RESTART_PORT_ENV

    env = dict(os.environ)
    if port:
        env[RESTART_PORT_ENV] = str(port)
    exe = Path(sys.executable)
    flags = 0
    if sys.platform == "win32":
        if windowless:
            quiet = exe.with_name("pythonw.exe")
            exe = quiet if quiet.exists() else exe
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            flags = subprocess.CREATE_NEW_CONSOLE
    if frozen():  # the exe is the app; it has no console to begin with
        args = [str(exe), *sys.argv[1:]]
    else:
        args = [str(exe), "-m", "finals_clipper", *sys.argv[1:]]
    subprocess.Popen(args, cwd=Path.cwd(), env=env, creationflags=flags, close_fds=True)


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

    def keep_scan(info: VideoInfo, tracks: dict[EventType, Any], fps: float) -> None:
        """As session mode does: the recording's moments can be checked without a new scan."""
        from finals_clipper.review.library import save_scan

        if args.dry_run or args.event:
            return  # a partial scan would hide the other event types' moments
        try:
            save_scan(video, info, tracks, config, fps=fps)
        except Exception as exc:  # the clips matter more
            print(f"warning: the scan was not saved for review: {exc}", file=sys.stderr)

    try:
        result = process_recording(
            video,
            config,
            output_dir=out,
            kinds=args.event,
            fps=args.fps,
            hwaccel=args.hwaccel or config.review.hwaccel,
            dry_run=args.dry_run,
            progress=ProgressPrinter(),
            on_scored=keep_scan,
        )
    except MediaError as exc:
        raise ValueError(str(exc)) from exc
    print()
    counts: dict[str, int] = {}
    for e in result.events:
        counts[e.kind.value] = counts.get(e.kind.value, 0) + 1
    found = ", ".join(f"{n} {kind}" for kind, n in counts.items()) or "no events"
    print(f"{found}; {len(result.clips)} clips -> {out}")
    if result.dropped:
        skipped = " ".join(f"{e.kind.label}@{_clock(e.at.mono)}" for e in result.dropped)
        print(f"  not yours (appeared while you were dead): {skipped}")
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
    from finals_clipper.ui.live import VideoFileSource

    config_path: Path = args.config.resolve()
    try:
        config: AppConfig | None = load_config(config_path)
    except ConfigError as exc:
        print(f"warning: no live detector until the config is fixed ({exc})", file=sys.stderr)
        config = None
    _use_language(config)
    source: FrameSource | None = None
    if config is not None and args.video:
        video: Path = args.video.resolve()
        if not video.is_file():
            raise ValueError(f"video not found: {video}")
        source = VideoFileSource(
            video,
            fps=args.fps or 10.0,
            start_s=parse_time(args.start) if args.start else 0.0,
            hwaccel=args.hwaccel,
        )
    elif config is not None and args.fps:
        from finals_clipper.capture import ScreenSource

        source = ScreenSource(config.game.process_names, fps=args.fps)
    return run_app(
        config_path,
        config,
        source=source,
        out=args.out.resolve() if args.out else None,
        port=args.port,
        open_browser=not args.no_browser,
        restartable=True,
        session=not args.no_session,
    )


def cmd_tray(args: argparse.Namespace) -> int:
    """The app in the notification area, without a console (started by `pythonw`)."""
    import logging

    from finals_clipper.tray import run_tray

    config_path: Path = args.config.resolve()
    try:
        config: AppConfig | None = load_config(config_path)
    except ConfigError as exc:
        print(f"warning: no live detector until the config is fixed ({exc})", file=sys.stderr)
        config = None
    _use_language(config)
    if config is not None:
        from finals_clipper.session import setup_logging

        setup_logging(config.session.log_file)

    def tray(base: str, status: StatusApp) -> None:
        try:
            run_tray(
                base,
                status.status_payload,
                config_path=config_path,
                clip_dir=status.output_dir,
                quit=status.quit,
                developer=lambda: status.developer,
                report=lambda: status.make_report(reveal=True),
            )
        except Exception:
            logging.getLogger("finals_clipper").exception("the tray icon failed")
            raise

    # The first start shows the set-up wizard: the config was just made from the defaults.
    first = bool(getattr(args, "first_run", False))
    return run_app(
        config_path,
        config,
        open_browser=first,
        open_path="/welcome" if first else "/",
        foreground=tray,
        restartable=True,
    )


def cmd_autostart(args: argparse.Namespace) -> int:
    from finals_clipper import autostart

    if args.action == "on":
        link = autostart.enable(args.config.resolve())
        program, rest, _ = autostart.launch_command(args.config.resolve())
        print(f"starts with Windows: {link}\n  runs {program} {' '.join(rest)}")
    elif args.action == "off":
        print("removed" if autostart.disable() else "was not on")
    else:
        link = autostart.shortcut_path()
        print(f"on: {link}" if autostart.is_enabled() else "off")
    return 0


def cmd_session(args: argparse.Namespace) -> int:
    import logging
    import threading

    from finals_clipper.filelock import FileLock
    from finals_clipper.session import SessionRunner, setup_logging

    config = load_config(args.config)
    _use_language(config)
    lock = FileLock(config.session.log_file.parent / APP_LOCK)
    if not lock.acquire():
        print(f"Finals Clipper is already running: {lock.read().strip() or 'elsewhere'}")
        return 1
    lock.write("session (no page)")
    setup_logging(config.session.log_file)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    logging.getLogger("finals_clipper").addHandler(console)
    runner = SessionRunner.from_config(config, output_dir=args.out.resolve() if args.out else None)
    print(f"session mode: log in {config.session.log_file}  (Ctrl+C to stop)", flush=True)
    stop = threading.Event()
    try:
        while not stop.is_set():
            try:
                runner.step()
            except Exception:  # as SessionRunner.run: a bug must not end the session
                logging.getLogger("finals_clipper").exception("session step failed")
            stop.wait(2.0)
    except KeyboardInterrupt:
        pass
    finally:
        runner.stop()
        runner.processor.wait(timeout=3600)
        lock.release()
    return 0


def cmd_compress(args: argparse.Namespace) -> int:
    from finals_clipper.encode import encode_pending, pending_clips, resolve
    from finals_clipper.storage import GB

    config = load_config(args.config)
    out: Path = (args.out.resolve() if args.out else None) or config.clip.output_dir
    enc = config.clip.encode
    if enc.codec == "copy":
        print('[clip.encode] codec = "copy": clips are kept as cut')
        return 0
    found = resolve(enc)
    if found is None:
        print('[clip.encode] codec = "auto": no GPU encoder this ffmpeg can use')
        return 1
    enc = found
    todo = pending_clips(out, enc)
    size = sum((p.parent / s.clip).stat().st_size for p, s in todo)
    print(f"{len(todo)} clips not re-encoded yet in {out}, {size / GB:.1f} GB; with {enc.label}")
    if args.dry_run or not todo:
        return 0

    def show(i: int, n: int) -> None:
        print(f"\r  {i + 1}/{n}", end="", flush=True)

    done = encode_pending(out, enc, progress=show, keys_position=config.clip.keys_burn_position())
    print()
    if done is None:
        print("another pass is running (the app): try again once it is done")
        return 1
    print(
        f"encoded {done.encoded}, kept as cut {done.kept}, failed {done.failed}: "
        f"{done.before / GB:.1f} GB -> {done.after / GB:.1f} GB"
    )
    return 1 if done.failed else 0


def cmd_prune(args: argparse.Namespace) -> int:
    from finals_clipper.process import GB, prune

    config = load_config(args.config)
    out: Path = (args.out.resolve() if args.out else None) or config.clip.output_dir
    keep = config.scoring
    removed = prune(
        out,
        keep_min_score=keep.keep_min_score,
        keep_low_days=keep.keep_low_days,
        max_total_bytes=round(keep.keep_max_gb * GB),
        now=datetime.now(),
        dry_run=args.dry_run,
    )
    verb = "would delete" if args.dry_run else "deleted"
    limit = f", or over {keep.keep_max_gb:g} GB in all" if keep.keep_max_gb else ""
    print(
        f"{verb} {len(removed)} clips scoring below {keep.keep_min_score:g} "
        f"older than {keep.keep_low_days:g} days{limit}"
    )
    for path in removed:
        print(f"  {path}")

    from finals_clipper.storage import GB as GIB
    from finals_clipper.storage import prune_recordings

    st = config.storage
    gone = prune_recordings(
        config.review.recordings_dirs,
        list(config.detection),
        keep_days=st.keep_days,
        max_gb=st.max_gb,
        dry_run=args.dry_run,
    )
    rule = f"scanned, not reviewed, older than {st.keep_days:g} days" if st.keep_days else ""
    if st.max_gb:
        rule += f"{', or ' if rule else ''}over {st.max_gb:g} GB in all"
    print(f"{verb} {len(gone)} recordings ({rule or 'storage rules off'})")
    for r in gone:
        print(f"  {r.path}  {r.size / GIB:.1f} GB")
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
        f"game:      {' / '.join(game.process_names)} (foreground only: {game.require_foreground})",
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
        f"{clip.post_roll_s} s, one clip while events are < {clip.merge_gap_s} s apart)",
        f"scoring:   keep clips below {keep.keep_min_score:g} for {keep.keep_low_days:g} days",
        f"obs:       ws://{config.obs.host}:{config.obs.port}, password "
        f"{'set' if config.obs.password() else 'NOT set'} (env {config.obs.password_env})",
        f"session:   {session_line(config)}",
    ]
    return "\n".join(lines)


def session_line(config: AppConfig) -> str:
    s = config.session
    if not s.enabled:
        return "off ([session] enabled = false)"
    after = "cut clips" if s.process else "nothing"
    source = "delete the recording" if s.delete_source else "keep the recording"
    obs = "starts and closes OBS" if config.obs.process.manage else "uses an OBS you start"
    if s.mode == "live":
        saves = "logs the clips it would save (dry run)" if s.dry_run else "saves clips"
        return (
            f"live: replay buffer during a match, {saves} at {config.capture.fps} fps, "
            f"{obs}; no recording; log {s.log_file}"
        )
    return f"records the game, {obs}; after it: {after}, {source}; log {s.log_file}"


if __name__ == "__main__":
    sys.exit(main())
