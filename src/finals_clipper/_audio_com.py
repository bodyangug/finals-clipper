# ruff: noqa: RUF012, N802 - COM declarations: class-level lists are how comtypes reads them
"""Windows' audio COM interfaces for process loopback (`process_audio`), Windows only.

Not type checked: comtypes builds these types at run time.
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import HRESULT, POINTER, c_uint32, c_uint64, c_void_p, wintypes
from typing import Any

import comtypes
from comtypes import COMMETHOD, GUID, IUnknown


class WaveFormat(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]  # fmt: skip


class LoopbackParams(ctypes.Structure):
    _fields_ = [
        ("ActivationType", ctypes.c_int), ("TargetProcessId", wintypes.DWORD),
        ("ProcessLoopbackMode", ctypes.c_int),
    ]  # fmt: skip


class Blob(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", c_void_p)]


class PropVariant(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD), ("r1", wintypes.WORD), ("r2", wintypes.WORD),
        ("r3", wintypes.WORD), ("blob", Blob),
    ]  # fmt: skip


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetBuffer", (["out"], POINTER(c_void_p), "data"),
                  (["out"], POINTER(c_uint32), "frames"),
                  (["out"], POINTER(wintypes.DWORD), "flags"),
                  (["out"], POINTER(c_uint64), "devpos"),
                  (["out"], POINTER(c_uint64), "qpcpos")),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "frames")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "frames")),
    ]  # fmt: skip


class IAudioClient(IUnknown):
    _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Initialize", (["in"], ctypes.c_int, "mode"),
                  (["in"], wintypes.DWORD, "flags"), (["in"], ctypes.c_longlong, "buffer"),
                  (["in"], ctypes.c_longlong, "period"), (["in"], POINTER(WaveFormat), "fmt"),
                  (["in"], c_void_p, "session")),
        COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(c_uint32), "n")),
        COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(ctypes.c_longlong), "n")),
        COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(c_uint32), "n")),
        COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], ctypes.c_int, "m"),
                  (["in"], c_void_p, "f"), (["out"], POINTER(c_void_p), "c")),
        COMMETHOD([], HRESULT, "GetMixFormat", (["out"], POINTER(c_void_p), "f")),
        COMMETHOD([], HRESULT, "GetDevicePeriod", (["out"], POINTER(ctypes.c_longlong), "d"),
                  (["out"], POINTER(ctypes.c_longlong), "m")),
        COMMETHOD([], HRESULT, "Start"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wintypes.HANDLE, "h")),
        COMMETHOD([], HRESULT, "GetService", (["in"], POINTER(GUID), "iid"),
                  (["out"], POINTER(POINTER(IUnknown)), "obj")),
    ]  # fmt: skip


class IActivateAudioInterfaceAsyncOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetActivateResult", (["out"], POINTER(HRESULT), "hr"),
                  (["out"], POINTER(POINTER(IUnknown)), "iface")),
    ]  # fmt: skip


class IActivateAudioInterfaceCompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [
        COMMETHOD([], HRESULT, "ActivateCompleted",
                  (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "op")),
    ]  # fmt: skip


class IAgileObject(IUnknown):  # the handler is called on any thread
    _iid_ = GUID("{94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90}")
    _methods_ = []


class Handler(comtypes.COMObject):
    _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

    def __init__(self) -> None:
        super().__init__()
        self.done = threading.Event()
        self.client: Any = None
        self.error = 0

    def ActivateCompleted(self, op: Any) -> int:
        try:
            hr, iface = op.GetActivateResult()
            self.error = hr
            if hr == 0:
                self.client = iface.QueryInterface(IAudioClient)
        except Exception as exc:
            self.error = getattr(exc, "hresult", None) or -1
        finally:
            self.done.set()
        return 0


activate = ctypes.windll.mmdevapi.ActivateAudioInterfaceAsync
activate.restype = HRESULT
activate.argtypes = [
    wintypes.LPCWSTR, POINTER(GUID), POINTER(PropVariant),
    POINTER(IActivateAudioInterfaceCompletionHandler),
    POINTER(POINTER(IActivateAudioInterfaceAsyncOperation)),
]  # fmt: skip
