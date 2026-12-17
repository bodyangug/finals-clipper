"""Child processes that end with the app, however it ends (Windows job object).

The built-in capture's ffmpeg outlived an app that was closed: it went on capturing the
game into the next app's buffer folder. Processes put in this app's job are killed by
Windows when the app's last handle to the job goes, which is when the app's process ends.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes
from typing import Any

log = logging.getLogger(__name__)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]  # fmt: skip


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_job: int | None = None
_lock = threading.Lock()


def _app_job() -> int | None:
    """This app's job, made once; None where there is none to make."""
    global _job
    with _lock:
        if _job is None and sys.platform == "win32":
            kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            handle = kernel.CreateJobObjectW(None, None)
            if not handle:
                return None
            info = _ExtendedLimits()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(
                wintypes.HANDLE(handle),
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                kernel.CloseHandle(wintypes.HANDLE(handle))
                return None
            _job = handle  # never closed: it goes with the app's process
        return _job


def end_with_app(process: object) -> bool:
    """Put a started `subprocess.Popen` in the app's job; False if it could not be."""
    handle = getattr(process, "_handle", None)
    if handle is None:  # not a Windows process (a stand-in in tests)
        return False
    job = _app_job()
    if job is None:
        return False
    kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    if kernel.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(handle))):
        return True
    log.debug("child not put in the app's job: error %d", ctypes.get_last_error())
    return False
