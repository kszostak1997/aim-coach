"""Windows desktop context at ~10 Hz: which exe owns the foreground window and whether the
cursor is hidden or clipped (mouse-look in a match vs. a menu).

Reads only desktop/window-manager state through user32. The game process is only looked up by
pid for its *name* (psutil), never opened for memory access.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

import psutil

from .base import ContextSample, now_us

if sys.platform != "win32":  # pragma: no cover - import guard
    raise ImportError("context_win is Windows-only")

user32 = ctypes.WinDLL("user32", use_last_error=True)

CURSOR_SHOWING = 0x00000001
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]


user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]


class WinContext:
    name = "context_win"

    def __init__(self) -> None:
        self._pid_names: dict[int, str] = {}

    def _exe_for_pid(self, pid: int) -> str:
        name = self._pid_names.get(pid)
        if name is None:
            try:
                name = psutil.Process(pid).name().lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                name = ""
            if len(self._pid_names) > 256:
                self._pid_names.clear()
            self._pid_names[pid] = name
        return name

    def sample(self) -> ContextSample:
        t = now_us()
        hwnd = user32.GetForegroundWindow()
        pid = wintypes.DWORD(0)
        if hwnd:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = self._exe_for_pid(pid.value) if pid.value else ""

        ci = CURSORINFO()
        ci.cbSize = ctypes.sizeof(CURSORINFO)
        hidden = bool(user32.GetCursorInfo(ctypes.byref(ci))) and not (ci.flags & CURSOR_SHOWING)

        clip = wintypes.RECT()
        clipped = False
        if user32.GetClipCursor(ctypes.byref(clip)):
            vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
            vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
            vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
            vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
            clipped = (clip.right - clip.left) < vw or (clip.bottom - clip.top) < vh or (
                clip.left > vx or clip.top > vy)
        return ContextSample(t, exe, hidden, clipped)
