# Changelog

## Unreleased

- Built-in capture, no OBS needed (`[session] recorder = "builtin"`, experimental): the
  game's window captured by ffmpeg (Windows.Graphics.Capture) and encoded on the GPU into a
  rolling buffer on disk, the game's own sound through Windows' process loopback, the save
  key read by the app. Clips are cut from it as from OBS's buffer.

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
