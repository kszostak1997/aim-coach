"""Start/stop recording sessions when the game process runs.

Only the process *list* is read (names via psutil). The game process itself is never opened.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable

import psutil

log = logging.getLogger(__name__)


def running_process_names() -> set[str]:
    names = set()
    for p in psutil.process_iter(["name"]):
        name = p.info.get("name")
        if name:
            names.add(name.lower())
    return names


class ProcessWatcher:
    """Polls the process list and calls ``on_start(exe)`` / ``on_stop(exe)``.

    ``stop_grace_polls`` consecutive misses are needed before a stop, so a brief gap (e.g. the
    game relaunching itself) does not split a session.
    """

    def __init__(
        self,
        exe_names: Iterable[str],
        on_start: Callable[[str], None],
        on_stop: Callable[[str], None],
        *,
        interval_s: float = 2.0,
        stop_grace_polls: int = 2,
        lister: Callable[[], set[str]] = running_process_names,
    ):
        self.exe_names = {n.lower() for n in exe_names}
        self.on_start = on_start
        self.on_stop = on_stop
        self.interval_s = interval_s
        self.stop_grace_polls = stop_grace_polls
        self.lister = lister
        self.active: str | None = None
        self._misses = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll(self) -> None:
        try:
            running = self.lister() & self.exe_names
        except Exception:
            log.exception("process list failed")
            return
        if self.active is None:
            if running:
                self.active = min(running)
                self._misses = 0
                log.info("game started: %s", self.active)
                self.on_start(self.active)
        elif self.active in running or running:
            self._misses = 0
        else:
            self._misses += 1
            if self._misses >= self.stop_grace_polls:
                exe, self.active = self.active, None
                log.info("game stopped: %s", exe)
                self.on_stop(exe)

    def run(self) -> None:
        while not self._stop.is_set():
            self.poll()
            self._stop.wait(self.interval_s)
        if self.active is not None:
            exe, self.active = self.active, None
            self.on_stop(exe)

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="aimcoach-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
