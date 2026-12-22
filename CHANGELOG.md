# Changelog

## Unreleased

- **Removed: OBS and record mode.** The app records the game itself now, with nothing else to
  install: the game's window captured by ffmpeg (Windows.Graphics.Capture) and encoded on an
  NVIDIA GPU into a rolling buffer of one-second pieces on disk, the game's own sound through
  Windows' process loopback (Windows 11), the save key read by the app. An NVIDIA card is
  required. Gone with it: whole-match recordings, their review pages, and the commands
  `review`, `calibrate`, `eval` and `process`. A config from before still loads: what is
  retired is ignored, the save key and the recording's settings are taken over. The app does
  not change what it once set up in OBS; its `FinalsClipper` profile and scenes can be
  removed there by hand.
- The first-start wizard has two steps: the folder and the key, then play.
- Clips: pick several (the box on a card, Ctrl+click, Shift+click for a run, Ctrl+A) and
  copy them to the clipboard together, make their Discord copies in one go (all of them
  then on the clipboard), or delete them with one question.
- Fixed: the key overlay was missing from a match's first clips. Since clips are cut after
  the match, the keys of its first minutes were gone by then (180 s were kept; an hour is).
- A compressed clip that cannot replace the original because a player has it open is
  tried again for a few seconds instead of waiting for the next pass.
- The recording's sound is in step with the picture. It lagged ~0.2 s from the
  capture's start (more under load): ffmpeg counted the picture's time from the window's
  first frame and the sound's from its first sample. Both now count from the capture's
  launch; measured on a window that flashes and beeps at once: 180 ms before, 10-17 ms
  after (the window's own).
- The recording's sound no longer falls behind the picture. When Windows handed
  the game's sound over late, its time had already been filled with silence, and the late
  sound was kept as well: each time the sound slipped further behind, for the rest of the
  evening. Such sound is now dropped, and the log says how much (`process audio: … ms
  came late`).
- Clips are re-encoded only to lay their keys on or when their bitrate is high, and only
  after the game's exit: they are compact as cut (an evening's 71 clips: 3627 MB as cut,
  3612 MB re-encoded).
- The game closing its window at exit is not reported as the capture failing.
- The recording deletes its buffer's pieces (~200 MB) when the game exits, once
  what the match needed is saved, instead of leaving them until the next game.
- When the recording stops, the page says which ffmpeg ended, its exit code and
  its real reason, not a note on the sound's channel layout.
- A session error that repeats every step is logged with its traceback once, then briefly
  (it once wrote the same traceback 487 times in a match).
- The clips page says the clipper does not answer when it is closed or
  restarting, instead of a fetch or JSON error.
- Unused code removed; tests for the game's sound capture.

## 1.0.0 — 2026-12-16

The first release for players: a Windows app (`FinalsClipper.exe`, one folder, ffmpeg
inside) that clips The Finals matches by itself.

**Clipping**
- Live mode (the default): during a match OBS keeps a 90 s replay buffer; the app watches the
  screen, and each own elimination, assist or revive (chained when they follow within 15 s)
  is saved as a clip cut out of the buffer without re-encoding. During the match only the
  buffer is saved; the clips are cut once it is over, below the game's CPU and disk priority,
  so a save mid-fight costs the game as little as it can.
- Only matches: the loadout HUD starts a match, the HUD and the death bar keep it going.
- Events seen while dead (killcam, spectating) are not yours unless their own score row
  shows; kills made just before dying count.
- OBS's hotkey (F8 by default) saves the last 30 s as a clip.
- Record mode: whole matches recorded, clips cut after the game; recordings can be reviewed
  moment by moment and cut by the answers (developer mode).
- Clips are scored (multi-kills first), named after their events, and re-encoded on the GPU
  (AV1 / HEVC / H.264 by what the card can do) between matches, in the game's menus, and
  once it is closed, ~6x smaller.
- Other screen sizes: templates are scaled to the HUD (tuned at 1440p, checked on 1080p
  recordings; native 1080p, ultrawide and other HUD scales not checked yet).

**The app**
- Tray icon with the state as a coloured dot; one local page (127.0.0.1 only): overview,
  clips (player, rename, delete, share), settings, about.
- First-start wizard: clips folder, OBS set up in one click (own profile and scene
  collection, WebSocket with a generated password kept in a user environment variable).
- OBS is started hidden for a game and closed after it.
- Notifications after a match (and when a long match found nothing), low disk space.
- "For Discord": a copy under 10 MB on the clipboard with a caption; copy; show in folder.
- Optional key and mouse overlay on the Discord copy (off by default; key states polled
  only during a match while the game is in front).
- Problem report: a zip of logs, settings and machine info, with secrets removed.
- Russian and English interface (automatic by Windows language).
- Developer mode: detector panel, recordings review, advanced settings, config editor.

**Privacy**
- Nothing leaves the computer; no telemetry, no update checks.
- Nothing is injected into the game; no memory is read; no input is simulated.
