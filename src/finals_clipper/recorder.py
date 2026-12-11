"""The recorder interface: whatever keeps the replay buffer and writes clip files.

The only implementation planned for now is OBS (`OBSClient` + `ObsLauncher`), but the rest
of the app talks to this protocol only, so another backend (e.g. ffmpeg) can be added later
without touching detection or clip logic.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


class Recorder(Protocol):
    def ensure_ready(self) -> None:
        """Make sure the backend is running and reachable (e.g. launch OBS hidden)."""

    def arm(self) -> None:
        """Start keeping the replay buffer."""

    def disarm(self) -> None:
        """Stop the replay buffer."""

    def save(self) -> None:
        """Write the current buffer to a file.

        Asynchronous: the file path is reported later through the callback given to
        `on_saved`, in the same order as the `save` calls.
        """

    def on_saved(self, callback: Callable[[Path], None]) -> None:
        """Register the function to call with each saved file's path."""

    def shutdown(self) -> None:
        """Stop the buffer and release the backend (e.g. close the OBS it launched)."""
