# PyInstaller spec: `uv run python packaging/build.py` (makes the icon, then runs this).
# One folder (dist/FinalsClipper) rather than one file: it starts faster and antivirus
# programs flag one-file Python exes far more often.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent  # noqa: F821 (PyInstaller defines SPECPATH)

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT / "src")],
    datas=[
        *collect_data_files("finals_clipper"),  # pages, theme, logo, default config
        (str(ROOT / "templates"), "templates"),  # the detector's templates
    ],
    hiddenimports=[*collect_submodules("finals_clipper"), "pystray._win32"],
    excludes=["tkinter", "matplotlib", "IPython", "pytest", "mypy"],
    # pystray is LGPL: kept as its own .py files in _internal\pystray, so it can be replaced.
    module_collection_mode={"pystray": "py"},
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FinalsClipper",
    icon=str(ROOT / "packaging" / "icon.ico"),
    console=False,  # a tray app: no console window
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="FinalsClipper", upx=False)  # noqa: F821
