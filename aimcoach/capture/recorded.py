"""Recorded-file capture backend, for development and tests without Windows.

It plays back the mouse events of a recorded session (``mouse.parquet``) or any Parquet/CSV
with columns ``t_us, dx, dy`` (``buttons, wheel, device`` optional) into a Recorder sink, either
as fast as possible or in real time.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np
import polars as pl

from .base import MouseEvent, MouseSink, now_us


def read_events(path: Path) -> pl.DataFrame:
    path = Path(path)
    if path.is_dir():
        path = path / "mouse.parquet"
    df = pl.read_parquet(path) if path.suffix == ".parquet" else pl.read_csv(path)
    for col, default in (("buttons", 0), ("wheel", 0), ("device", 0)):
        if col not in df.columns:
            df = df.with_columns(pl.lit(default).alias(col))
    return df.select("t_us", "dx", "dy", "buttons", "wheel", "device").sort("t_us")


class RecordedFileBackend:
    name = "recorded"

    def __init__(self, source: Path | pl.DataFrame, *, realtime: bool = False,
                 speed: float = 1.0, rebase_time: bool = True):
        self.df = source if isinstance(source, pl.DataFrame) else read_events(source)
        self.realtime = realtime
        self.speed = speed
        self.rebase_time = rebase_time
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.done = threading.Event()

    def devices(self) -> dict[int, str]:
        return {int(d): f"recorded:{d}" for d in self.df["device"].unique().to_list()}

    def start(self, sink: MouseSink) -> None:
        self._thread = threading.Thread(target=self._run, args=(sink,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def wait(self, timeout: float | None = None) -> bool:
        return self.done.wait(timeout)

    def _run(self, sink: MouseSink) -> None:
        cols = [self.df[c].to_numpy() for c in ("t_us", "dx", "dy", "buttons", "wheel", "device")]
        t = cols[0].astype(np.int64)
        shift = (now_us() - int(t[0])) if (self.rebase_time and len(t)) else 0
        t0_wall = time.perf_counter()
        for i in range(len(t)):
            if self._stop.is_set():
                break
            if self.realtime:
                due = (t[i] - t[0]) / 1e6 / self.speed
                lag = due - (time.perf_counter() - t0_wall)
                if lag > 0.001:
                    time.sleep(lag)
            sink(MouseEvent(int(t[i]) + shift, int(cols[1][i]), int(cols[2][i]),
                            int(cols[3][i]), int(cols[4][i]), int(cols[5][i])))
        self.done.set()
