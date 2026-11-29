"""Backend-neutral types for mouse and context capture."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

# Button bit flags stored in MouseEvent.buttons (state *changes*, same layout as Windows
# RI_MOUSE_* usButtonFlags so the Windows backend can copy them through).
LEFT_DOWN, LEFT_UP = 0x0001, 0x0002
RIGHT_DOWN, RIGHT_UP = 0x0004, 0x0008
MIDDLE_DOWN, MIDDLE_UP = 0x0010, 0x0020
X1_DOWN, X1_UP = 0x0040, 0x0080
X2_DOWN, X2_UP = 0x0100, 0x0200
WHEEL, HWHEEL = 0x0400, 0x0800


def now_us() -> int:
    """Monotonic microseconds. On Windows ``perf_counter_ns`` is QueryPerformanceCounter."""
    return time.perf_counter_ns() // 1000


@dataclass(frozen=True, slots=True)
class MouseEvent:
    t_us: int  # monotonic (QPC) microseconds
    dx: int
    dy: int
    buttons: int = 0
    wheel: int = 0
    device: int = 0  # small integer id, see device names in session meta


@dataclass(frozen=True, slots=True)
class ContextSample:
    t_us: int
    foreground_exe: str
    cursor_hidden: bool
    cursor_clipped: bool

    @property
    def in_match(self) -> bool:
        # Hidden/clipped cursor while the game has focus = mouse-look, not a menu.
        return self.cursor_hidden or self.cursor_clipped


MouseSink = Callable[[MouseEvent], None]


class MouseBackend(Protocol):
    name: str

    def start(self, sink: MouseSink) -> None: ...
    def stop(self) -> None: ...
    def devices(self) -> dict[int, str]: ...


class ContextBackend(Protocol):
    name: str

    def sample(self) -> ContextSample: ...


class NullContext:
    """Context source for platforms without one: game always focused, cursor hidden."""

    name = "null"

    def __init__(self, exe: str = ""):
        self.exe = exe

    def sample(self) -> ContextSample:
        return ContextSample(now_us(), self.exe, True, False)


def default_mouse_backend() -> MouseBackend:
    if sys.platform == "win32":
        from .raw_input_win import RawInputBackend

        return RawInputBackend()
    raise RuntimeError(
        "Live mouse capture is only available on Windows. Use the recorded-file backend "
        "(aimcoach.capture.recorded) for development on other platforms."
    )


def default_context_backend(exe: str = "") -> ContextBackend:
    if sys.platform == "win32":
        from .context_win import WinContext

        return WinContext()
    return NullContext(exe)
