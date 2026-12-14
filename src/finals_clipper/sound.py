"""A short chime when a live clip is saved, so the player knows the moment was kept.

The chime is made here (two soft rising tones, ~0.25 s), not taken from the Windows sound
scheme, which may be silent. `[clip] sound_file` plays a WAV of one's own instead. Playback
is asynchronous and never raises: a missing sound must not cost a clip.
"""

from __future__ import annotations

import io
import logging
import math
import struct
import sys
import threading
import wave
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

RATE = 22050


def chime(volume: float = 0.25) -> bytes:
    """WAV bytes: 660 Hz then 880 Hz, each with a quick fade in and out."""
    samples: list[int] = []
    for freq, length_s in ((660.0, 0.11), (880.0, 0.14)):
        n = round(RATE * length_s)
        fade = round(RATE * 0.015)
        for i in range(n):
            envelope = min(1.0, i / fade, (n - 1 - i) / fade)
            value = volume * envelope * math.sin(2 * math.pi * freq * i / RATE)
            samples.append(round(value * 32767))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buffer.getvalue()


_CHIME = chime()


def _play(sound_file: Path | None) -> None:
    import winsound

    try:
        if sound_file is not None:
            winsound.PlaySound(str(sound_file), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
        else:
            winsound.PlaySound(_CHIME, winsound.SND_MEMORY)
    except RuntimeError as exc:  # no audio device, unreadable file
        log.warning("could not play the clip sound: %s", exc)


def play_saved(sound_file: Path | None = None) -> None:
    """Play the chime (or `sound_file`) without waiting for it."""
    if sys.platform != "win32":
        return
    # winsound plays from memory only synchronously: wait on a thread of its own.
    threading.Thread(target=_play, args=(sound_file,), name="clip-sound", daemon=True).start()
