"""Finals Clipper: passive auto-clipper for The Finals, driven by on-screen events."""

from __future__ import annotations


def version() -> str:
    """The app's version, from its package metadata (the exe carries it too)."""
    from importlib import metadata

    try:
        return metadata.version("finals-clipper")
    except metadata.PackageNotFoundError:
        return "unknown"
