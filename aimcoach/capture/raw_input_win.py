"""Windows Raw Input mouse listener (passive).

A hidden message-only window registers for raw mouse input with RIDEV_INPUTSINK, so it receives
WM_INPUT even while the game has focus. This is the same OS facility any background app (e.g.
mouse software) uses. It does NOT hook, read or inject into the game, and it deliberately does
NOT pass RIDEV_NOLEGACY / RIDEV_CAPTUREMOUSE, so nothing about how the game receives input
changes.

Timestamps are QueryPerformanceCounter microseconds taken when the message is processed.
Every device's events are recorded with a small device id; the device with the most motion is
picked as "the" mouse at analysis time (Session.primary_device).
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes

from .base import MouseEvent, MouseSink, now_us

if sys.platform != "win32":  # pragma: no cover - import guard
    raise ImportError("raw_input_win is Windows-only")

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WM_INPUT = 0x00FF
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_QUIT = 0x0012
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIM_TYPEMOUSE = 0
RIDEV_INPUTSINK = 0x00000100
RIDEV_REMOVE = 0x00000001
HWND_MESSAGE = wintypes.HWND(-3)
MOUSE_MOVE_ABSOLUTE = 0x01
RI_MOUSE_WHEEL = 0x0400
RI_MOUSE_HWHEEL = 0x0800

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                             wintypes.LPARAM)


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT),
                ("dwFlags", wintypes.DWORD), ("hwndTarget", wintypes.HWND)]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD),
                ("hDevice", wintypes.HANDLE), ("wParam", wintypes.WPARAM)]


class _BUTTONS(ctypes.Structure):
    _fields_ = [("usButtonFlags", wintypes.USHORT), ("usButtonData", wintypes.USHORT)]


class _BUTTONS_UNION(ctypes.Union):
    _anonymous_ = ("s",)
    _fields_ = [("ulButtons", wintypes.ULONG), ("s", _BUTTONS)]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("usFlags", wintypes.USHORT), ("u", _BUTTONS_UNION),
                ("ulRawButtons", wintypes.ULONG), ("lLastX", wintypes.LONG),
                ("lLastY", wintypes.LONG), ("ulExtraInformation", wintypes.ULONG)]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON)]


user32.DefWindowProcW.restype = LRESULT
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                  wintypes.LPARAM]
user32.GetRawInputData.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                   ctypes.POINTER(wintypes.UINT), wintypes.UINT]
user32.GetRawInputData.restype = wintypes.UINT
user32.GetRawInputDeviceInfoW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                          ctypes.POINTER(wintypes.UINT)]
user32.GetRawInputDeviceInfoW.restype = wintypes.UINT
user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT,
                                           wintypes.UINT]
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                   wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                   wintypes.HINSTANCE, wintypes.LPVOID]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class RawInputBackend:
    name = "raw_input_win"

    def __init__(self) -> None:
        self._sink: MouseSink | None = None
        self._thread: threading.Thread | None = None
        self._hwnd: int | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._devices: dict[int, int] = {}  # hDevice -> small id
        self._device_names: dict[int, str] = {}
        self._wndproc = WNDPROC(self._proc)  # keep a reference
        self._buf = RAWINPUT()
        self._size = wintypes.UINT(ctypes.sizeof(RAWINPUT))

    def devices(self) -> dict[int, str]:
        return dict(self._device_names)

    def start(self, sink: MouseSink) -> None:
        self._sink = sink
        self._thread = threading.Thread(target=self._run, name="aimcoach-rawinput", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        if self._error:
            raise RuntimeError("raw input registration failed") from self._error

    def stop(self) -> None:
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        if self._thread:
            self._thread.join(timeout=5)

    # ---- window thread ---------------------------------------------------------------------
    def _run(self) -> None:
        try:
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = f"AimCoachRawInput{id(self)}"
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                raise ctypes.WinError(ctypes.get_last_error())
            hwnd = user32.CreateWindowExW(0, cls_name, "AimCoach", 0, 0, 0, 0, 0,
                                          HWND_MESSAGE, None, hinst, None)
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            self._hwnd = hwnd
            rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)  # generic desktop / mouse
            if not user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid)):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException as e:  # surface to start()
            self._error = e
            self._ready.set()
            return
        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_REMOVE, None)
        user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid))

    def _proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_INPUT:
            t = now_us()
            try:
                self._on_input(lparam, t)
            except Exception:
                log.exception("WM_INPUT handling failed")
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _on_input(self, lparam: int, t_us: int) -> None:
        size = wintypes.UINT(ctypes.sizeof(RAWINPUT))
        n = user32.GetRawInputData(lparam, RID_INPUT, ctypes.byref(self._buf), ctypes.byref(size),
                                   ctypes.sizeof(RAWINPUTHEADER))
        if n == 0xFFFFFFFF or self._buf.header.dwType != RIM_TYPEMOUSE:
            return
        m = self._buf.mouse
        if m.usFlags & MOUSE_MOVE_ABSOLUTE:  # tablets / remote desktop: not relative counts
            return
        flags = m.usButtonFlags
        wheel = ctypes.c_short(m.usButtonData).value if flags & (RI_MOUSE_WHEEL |
                                                                  RI_MOUSE_HWHEEL) else 0
        dev = self._device_id(self._buf.header.hDevice or 0)
        if self._sink:
            self._sink(MouseEvent(t_us, m.lLastX, m.lLastY, flags, wheel, dev))

    def _device_id(self, handle: int) -> int:
        dev = self._devices.get(handle)
        if dev is None:
            dev = len(self._devices)
            self._devices[handle] = dev
            self._device_names[dev] = _device_name(handle)
        return dev


def _device_name(handle: int) -> str:
    if not handle:
        return "unknown"
    size = wintypes.UINT(0)
    user32.GetRawInputDeviceInfoW(handle, RIDI_DEVICENAME, None, ctypes.byref(size))
    buf = ctypes.create_unicode_buffer(size.value + 1)
    if user32.GetRawInputDeviceInfoW(handle, RIDI_DEVICENAME, buf, ctypes.byref(size)) in (
        0xFFFFFFFF, 0
    ):
        return f"handle:{handle:#x}"
    return buf.value
