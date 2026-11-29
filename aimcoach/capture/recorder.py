"""Session recorder: ring buffer -> writer thread -> Parquet parts.

Layout of a session directory::

    meta.json            session metadata (start/end wall time, backend, devices, counts)
    mouse.parquet        t_us, dx, dy, buttons, wheel, device       (after stop)
    context.parquet      t_us, exe, cursor_hidden, cursor_clipped   (after stop)
    anchors.parquet      t_us, wall_ns                              (monotonic <-> wall clock)
    parts/               rolling part files while recording (crash-safe; merged on stop)

``t_us`` is monotonic (QueryPerformanceCounter on Windows). Anchors pair it with the wall clock
every 10 s so a recording can be matched to the match start times from the API/demo.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import polars as pl

from .base import ContextBackend, MouseBackend, MouseEvent, now_us

log = logging.getLogger(__name__)

EVENT_DTYPE = np.dtype(
    [("t_us", "i8"), ("dx", "i4"), ("dy", "i4"), ("buttons", "u2"), ("wheel", "i2"),
     ("device", "u2")]
)
MOUSE_SCHEMA = {"t_us": pl.Int64, "dx": pl.Int32, "dy": pl.Int32, "buttons": pl.UInt16,
                "wheel": pl.Int16, "device": pl.UInt16}


class RingBuffer:
    """Fixed-size single-producer/single-consumer buffer of mouse events.

    If the writer falls behind by more than ``capacity`` events the oldest are overwritten and
    counted in ``dropped`` (at 8 kHz the default holds ~65 s).
    """

    def __init__(self, capacity: int = 1 << 19):
        self.capacity = capacity
        self.buf = np.zeros(capacity, dtype=EVENT_DTYPE)
        self.head = 0  # total events written
        self.tail = 0  # total events read
        self.dropped = 0
        self._lock = threading.Lock()

    def push(self, e: MouseEvent) -> None:
        with self._lock:
            i = self.head % self.capacity
            self.buf[i] = (e.t_us, e.dx, e.dy, e.buttons, e.wheel, e.device)
            self.head += 1
            if self.head - self.tail > self.capacity:
                self.dropped += self.head - self.tail - self.capacity
                self.tail = self.head - self.capacity

    def drain(self) -> np.ndarray:
        with self._lock:
            n = self.head - self.tail
            if n <= 0:
                return np.empty(0, dtype=EVENT_DTYPE)
            start = self.tail % self.capacity
            end = start + n
            if end <= self.capacity:
                out = self.buf[start:end].copy()
            else:
                out = np.concatenate([self.buf[start:], self.buf[: end - self.capacity]])
            self.tail = self.head
            return out

    def __len__(self) -> int:
        return self.head - self.tail


@dataclass
class RecorderStats:
    n_events: int = 0
    dropped: int = 0
    parts: int = 0


class Recorder:
    def __init__(
        self,
        session_dir: Path,
        mouse: MouseBackend,
        context: ContextBackend | None = None,
        *,
        exe: str = "",
        anchor_interval_s: float = 10.0,
        context_hz: float = 10.0,
        flush_interval_s: float = 1.0,
        part_interval_s: float = 30.0,
        wall_ns: Callable[[], int] = time.time_ns,
        mono_us: Callable[[], int] = now_us,
    ):
        self.dir = Path(session_dir)
        self.parts_dir = self.dir / "parts"
        self.mouse = mouse
        self.context = context
        self.exe = exe
        self.anchor_interval_s = anchor_interval_s
        self.context_period = 1.0 / context_hz if context_hz > 0 else 0
        self.flush_interval_s = flush_interval_s
        self.part_interval_s = part_interval_s
        self.wall_ns = wall_ns
        self.mono_us = mono_us
        self.ring = RingBuffer()
        self.stats = RecorderStats()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._pending: list[np.ndarray] = []
        self._ctx_rows: list[tuple] = []
        self._ctx_lock = threading.Lock()
        self._anchors: list[tuple[int, int]] = []
        self._last_part = 0.0
        self.started_wall: float | None = None
        self.ended_wall: float | None = None

    # ---- lifecycle -------------------------------------------------------------------------
    def start(self) -> None:
        self.parts_dir.mkdir(parents=True, exist_ok=True)
        self.started_wall = self.wall_ns() / 1e9
        self._anchor()
        self._write_meta()
        self.mouse.start(self.ring.push)
        self._last_part = time.monotonic()
        self._spawn(self._writer_loop, "aimcoach-writer")
        if self.context is not None and self.context_period:
            self._spawn(self._context_loop, "aimcoach-context")

    def stop(self) -> RecorderStats:
        try:
            self.mouse.stop()
        finally:
            self._stop.set()
            for t in self._threads:
                t.join(timeout=10)
        self._anchor()
        self._collect()
        self._write_part()
        self.ended_wall = self.wall_ns() / 1e9
        self._consolidate()
        self.stats.dropped = self.ring.dropped
        self._write_meta()
        return self.stats

    def _spawn(self, fn: Callable[[], None], name: str) -> None:
        t = threading.Thread(target=fn, name=name, daemon=True)
        t.start()
        self._threads.append(t)

    # ---- threads ---------------------------------------------------------------------------
    def _writer_loop(self) -> None:
        last_anchor = time.monotonic()
        while not self._stop.wait(self.flush_interval_s):
            try:
                self._collect()
                now = time.monotonic()
                if now - last_anchor >= self.anchor_interval_s:
                    self._anchor()
                    last_anchor = now
                if now - self._last_part >= self.part_interval_s:
                    self._write_part()
            except Exception:  # never let the writer die silently mid-match
                log.exception("recorder writer error")

    def _context_loop(self) -> None:
        assert self.context is not None
        while not self._stop.wait(self.context_period):
            try:
                s = self.context.sample()
            except Exception:
                log.exception("context sample failed")
                continue
            with self._ctx_lock:
                self._ctx_rows.append(
                    (s.t_us, s.foreground_exe, s.cursor_hidden, s.cursor_clipped)
                )

    # ---- helpers ---------------------------------------------------------------------------
    def _anchor(self) -> None:
        # Bracket the wall clock read with two monotonic reads; use the midpoint.
        a = self.mono_us()
        w = self.wall_ns()
        b = self.mono_us()
        self._anchors.append(((a + b) // 2, w))

    def _collect(self) -> None:
        arr = self.ring.drain()
        if len(arr):
            self._pending.append(arr)
            self.stats.n_events += len(arr)

    def _write_part(self) -> None:
        self._last_part = time.monotonic()
        n = self.stats.parts
        if self._pending:
            arr = np.concatenate(self._pending)
            self._pending = []
            df = pl.DataFrame({k: arr[k] for k in EVENT_DTYPE.names}, schema=MOUSE_SCHEMA)
            df.write_parquet(self.parts_dir / f"mouse-{n:05d}.parquet")
        with self._ctx_lock:
            rows, self._ctx_rows = self._ctx_rows, []
        if rows:
            ctx_frame(rows).write_parquet(self.parts_dir / f"context-{n:05d}.parquet")
        if self._anchors:
            anchors_frame(self._anchors).write_parquet(self.dir / "anchors.parquet")
        self.stats.parts += 1

    def _consolidate(self) -> None:
        merge_parts(self.dir)

    def _write_meta(self) -> None:
        meta = {
            "version": 1,
            "exe": self.exe,
            "backend": getattr(self.mouse, "name", type(self.mouse).__name__),
            "context_backend": getattr(self.context, "name", None),
            "started_at": self.started_wall,
            "ended_at": self.ended_wall,
            "n_events": self.stats.n_events,
            "dropped": self.ring.dropped,
            "devices": {str(k): v for k, v in self.mouse.devices().items()},
        }
        (self.dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


def ctx_frame(rows: list[tuple]) -> pl.DataFrame:
    return pl.DataFrame(
        rows,
        schema={"t_us": pl.Int64, "exe": pl.Utf8, "cursor_hidden": pl.Boolean,
                "cursor_clipped": pl.Boolean},
        orient="row",
    )


def anchors_frame(rows: list[tuple[int, int]]) -> pl.DataFrame:
    return pl.DataFrame(rows, schema={"t_us": pl.Int64, "wall_ns": pl.Int64}, orient="row")


def merge_parts(session_dir: Path) -> None:
    """Merge parts/*.parquet into the final files. Safe to call on a crashed session."""
    session_dir = Path(session_dir)
    parts = session_dir / "parts"
    for prefix, schema in (("mouse", MOUSE_SCHEMA), ("context", None)):
        files = sorted(parts.glob(f"{prefix}-*.parquet")) if parts.exists() else []
        out = session_dir / f"{prefix}.parquet"
        frames = [pl.read_parquet(f) for f in files]
        if out.exists():
            frames.insert(0, pl.read_parquet(out))
        if frames:
            pl.concat(frames).sort("t_us").write_parquet(out)
        elif prefix == "mouse" and not out.exists():
            pl.DataFrame(schema=schema).write_parquet(out)
        for f in files:
            f.unlink()
    if parts.exists() and not any(parts.iterdir()):
        parts.rmdir()


# ---- reading sessions ------------------------------------------------------------------------
@dataclass
class Session:
    dir: Path
    meta: dict
    mouse: pl.DataFrame
    anchors: pl.DataFrame
    context: pl.DataFrame | None

    def wall_time_s(self, t_us: np.ndarray) -> np.ndarray:
        """Map monotonic microseconds to unix seconds via a linear fit of the anchors."""
        t_us = np.asarray(t_us, dtype=np.float64)
        a = self.anchors
        if a.height == 0:
            raise ValueError("session has no clock anchors")
        mt = a["t_us"].to_numpy().astype(np.float64)
        wt = a["wall_ns"].to_numpy().astype(np.float64) / 1e9
        if a.height == 1:
            return wt[0] + (t_us - mt[0]) / 1e6
        slope, icpt = np.polyfit(mt - mt[0], wt, 1)
        return icpt + slope * (t_us - mt[0])

    def primary_device(self) -> int | None:
        """The device with the most motion: the gaming mouse, chosen automatically."""
        if self.mouse.height == 0:
            return None
        agg = (
            self.mouse.group_by("device")
            .agg((pl.col("dx").abs() + pl.col("dy").abs()).sum().alias("travel"))
            .sort("travel", descending=True)
        )
        return int(agg["device"][0])


def load_session(session_dir: Path) -> Session:
    session_dir = Path(session_dir)
    if (session_dir / "parts").exists():
        merge_parts(session_dir)
    meta_path = session_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    mouse = pl.read_parquet(session_dir / "mouse.parquet")
    anchors_p = session_dir / "anchors.parquet"
    anchors = pl.read_parquet(anchors_p) if anchors_p.exists() else anchors_frame([])
    ctx_p = session_dir / "context.parquet"
    context = pl.read_parquet(ctx_p) if ctx_p.exists() else None
    return Session(session_dir, meta, mouse, anchors, context)


def write_session(session_dir: Path, mouse: pl.DataFrame, start_wall: float, *,
                  exe: str = "", backend: str = "recorded") -> dict:
    """Write a session directory directly from recorded events (development / imports).
    The first event is placed at ``start_wall``."""
    session_dir = Path(session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    mouse = mouse.select(list(MOUSE_SCHEMA)).cast(MOUSE_SCHEMA).sort("t_us")
    mouse.write_parquet(session_dir / "mouse.parquet")
    t = mouse["t_us"]
    first = int(t[0]) if len(t) else 0
    last = int(t[-1]) if len(t) else 0
    anchors = [(first + i, int((start_wall + (i) / 1e6) * 1e9))
               for i in range(0, max(last - first, 0) + 1, 10_000_000)]
    if anchors[-1][0] != last:
        anchors.append((last, int((start_wall + (last - first) / 1e6) * 1e9)))
    anchors_frame(anchors).write_parquet(session_dir / "anchors.parquet")
    meta = {"version": 1, "exe": exe, "backend": backend, "context_backend": None,
            "started_at": start_wall, "ended_at": start_wall + (last - first) / 1e6,
            "n_events": mouse.height, "dropped": 0, "devices": {}}
    (session_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta
