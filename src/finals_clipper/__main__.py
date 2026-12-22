"""Command-line entry point: `uv run finals-clipper <command>`; no command: the tray app.

Commands:
  tray        the app in the notification area
  ui          the app in a console
  session     the session alone, without the pages
  autostart   start the app with Windows: on, off, status
  check       validate config.toml and print a summary
  prune       delete old low-scoring clips
  compress    re-encode the clips that need it
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from finals_clipper.config import AppConfig, ConfigError, ensure_config, load_config
from finals_clipper.paths import default_config_path, frozen

if TYPE_CHECKING:
    from collections.abc import Callable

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

    sub.add_parser("tray", help="the app in the notification area, no console (autostart runs it)")
    auto = sub.add_parser("autostart", help="start the app (in the tray) with Windows")
    auto.add_argument("action", choices=["on", "off", "status"], nargs="?", default="status")

    ui = sub.add_parser("ui", help="the app: overview (game, recording, detector), clips, settings")
    ui.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    ui.add_argument("--port", type=int, default=0, help="local port (default: any free port)")
    ui.add_argument("--no-browser", action="store_true", help="do not open the browser")
    ui.add_argument(
        "--no-session", action="store_true", help="show the pages only: no clips ([session])"
    )

    ses = sub.add_parser("session", help="clip the game's matches, without the pages")
    ses.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")

    pr = sub.add_parser(
        "prune", help="delete old low-scoring clips and keep the folder in size (scoring.keep_*)"
    )
    pr.add_argument("--out", type=Path, help="clip folder (default: clip.output_dir)")
    pr.add_argument("--dry-run", action="store_true", help="list what would be deleted")

    comp = sub.add_parser(
        "compress",
        help="re-encode the clips that need it ([clip.encode]); the app does it too",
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
        if args.command == "prune":
            return cmd_prune(args)
        if args.command == "compress":
            return cmd_compress(args)
        if args.command == "ui":
            return cmd_ui(args)
        if args.command == "autostart":
            return cmd_autostart(args)
        if args.command == "session":
            return cmd_session(args)
        return cmd_tray(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def run_app(
    config_path: Path,
    config: AppConfig | None,
    *,
    out: Path | None = None,
    port: int = 0,
    open_browser: bool = True,
    open_path: str = "/",
    session: bool = True,
    foreground: Callable[[str, StatusApp], None] | None = None,
) -> int:
    """The app: the pages on a local server, the live detector and the session.

    With the session on, only one app runs per user: a second start opens the first one's
    page. `foreground(base, status)` holds the main thread instead of the server (the tray).
    """
    from finals_clipper.capture import ScreenSource
    from finals_clipper.ui.clips import ClipLibrary
    from finals_clipper.ui.live import LiveDetector
    from finals_clipper.ui.server import StatusApp
    from finals_clipper.web import serve

    works = config is not None and config.session.enabled and session
    live = None
    if config is not None:
        # The rules are tuned to capture.fps; pages without a session make do with less.
        fps = float(config.capture.fps) if works else 10.0
        live = LiveDetector(config, ScreenSource(config.game.process_names, fps=fps))
    runner = None
    lock = None
    if config is not None and live is not None and works:
        from finals_clipper.filelock import FileLock
        from finals_clipper.session import SessionRunner, setup_logging

        # Two apps would clip every event twice: the second one shows the first.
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
        live.add_listener(runner.clipper.on_event)
        runner.clips.submit()  # clips left from before (skipped in a game: its exit)
    status = StatusApp(config_path, live, output_dir=out, session=runner)
    try:
        serve(
            ClipLibrary(config, out),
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


def cmd_ui(args: argparse.Namespace) -> int:
    config_path: Path = args.config.resolve()
    try:
        config: AppConfig | None = load_config(config_path)
    except ConfigError as exc:
        print(f"warning: no live detector until the config is fixed ({exc})", file=sys.stderr)
        config = None
    _use_language(config)
    return run_app(
        config_path,
        config,
        out=args.out.resolve() if args.out else None,
        port=args.port,
        open_browser=not args.no_browser,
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
    print(f"session: log in {config.session.log_file}  (Ctrl+C to stop)", flush=True)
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
        runner.clips.wait(timeout=3600)
        lock.release()
    return 0


def cmd_compress(args: argparse.Namespace) -> int:
    from finals_clipper.clip_files import GB
    from finals_clipper.encode import encode_pending, pending_clips, resolve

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
    from finals_clipper.clip_files import GB, prune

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
    return 0


def summary(config: AppConfig) -> str:
    lines = [
        f"game:      {' / '.join(config.game.process_names)}",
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
    keep, r = config.scoring, config.recording
    lines += [
        f"clips:     {clip.output_dir} (pre-roll {clip.pre_roll_s} s, post-roll "
        f"{clip.post_roll_s} s, one clip while events are < {clip.merge_gap_s} s apart)",
        f"scoring:   keep clips below {keep.keep_min_score:g} for {keep.keep_low_days:g} days",
        f"recording: {r.codec} cq {r.cq}, {r.fps} fps, a {r.buffer_s:g} s buffer",
        f"session:   {session_line(config)}",
    ]
    return "\n".join(lines)


def session_line(config: AppConfig) -> str:
    s = config.session
    if not s.enabled:
        return "off ([session] enabled = false)"
    what = "only logs the clips it would save (dry run)" if s.dry_run else "clips the matches"
    return f"{what}; log {s.log_file}"


if __name__ == "__main__":
    sys.exit(main())
