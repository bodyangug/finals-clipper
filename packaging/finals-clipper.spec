# PyInstaller spec: `uv run python packaging/build.py` (makes the icon, then runs this).
# One folder (dist/FinalsClipper) rather than one file: it starts faster and antivirus
# programs flag one-file Python exes far more often.
from importlib import metadata
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent  # noqa: F821 (PyInstaller defines SPECPATH)

# The exe's version resource (Properties → Details): from the package's version.
VERSION = metadata.version("finals-clipper")
_v = tuple(int(p) for p in VERSION.split(".")[:3]) + (0,)
VERSION_FILE = ROOT / "build" / "version_info.txt"
VERSION_FILE.parent.mkdir(exist_ok=True)
VERSION_FILE.write_text(
    f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={_v}, prodvers={_v}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Finals Clipper'),
      StringStruct('FileDescription', 'Finals Clipper: auto-clipper for The Finals'),
      StringStruct('FileVersion', '{VERSION}'),
      StringStruct('InternalName', 'FinalsClipper'),
      StringStruct('LegalCopyright', 'Finals Clipper. Third-party licences: THIRD-PARTY-NOTICES.txt'),
      StringStruct('OriginalFilename', 'FinalsClipper.exe'),
      StringStruct('ProductName', 'Finals Clipper'),
      StringStruct('ProductVersion', '{VERSION}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""",
    encoding="utf-8",
)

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
# OpenCV's own FFmpeg (41 MB, LGPL) is for cv2.VideoCapture, which the app never uses: it
# reads video through the bundled ffmpeg.exe.
a.binaries = [b for b in a.binaries if "opencv_videoio_ffmpeg" not in b[0]]
a.datas = [d for d in a.datas if "opencv_videoio_ffmpeg" not in d[0]]
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FinalsClipper",
    icon=str(ROOT / "packaging" / "icon.ico"),
    version=str(VERSION_FILE),
    console=False,  # a tray app: no console window
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="FinalsClipper", upx=False)  # noqa: F821
