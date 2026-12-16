"""Build dist/FinalsClipper/FinalsClipper.exe: `uv run python packaging/build.py`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from finals_clipper.tray import make_icon

HERE = Path(__file__).resolve().parent


def main() -> int:
    mark = make_icon("idle", 256)
    mark.save(HERE / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (256, 256)])
    spec = HERE / "finals-clipper.spec"
    args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(spec)]
    return subprocess.call(args, cwd=HERE.parent)


if __name__ == "__main__":
    raise SystemExit(main())
