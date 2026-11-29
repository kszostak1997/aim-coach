import time

import numpy as np
import polars as pl

from aimcoach.capture.base import MouseEvent, NullContext
from aimcoach.capture.process_watch import ProcessWatcher
from aimcoach.capture.recorded import RecordedFileBackend
from aimcoach.capture.recorder import Recorder, RingBuffer, load_session, merge_parts, write_session


def test_ring_buffer_wraps_and_counts_drops():
    rb = RingBuffer(capacity=8)
    for i in range(5):
        rb.push(MouseEvent(i, 1, 0))
    assert list(rb.drain()["t_us"]) == [0, 1, 2, 3, 4]
    for i in range(12):
        rb.push(MouseEvent(100 + i, 1, 0))
    out = rb.drain()
    assert list(out["t_us"]) == list(range(104, 112))
    assert rb.dropped == 4


def _events(n=5000):
    rng = np.random.default_rng(0)
    return pl.DataFrame({
        "t_us": np.arange(n, dtype=np.int64) * 1000,
        "dx": rng.integers(-20, 20, n), "dy": rng.integers(-5, 5, n),
        "buttons": np.zeros(n, dtype=np.uint16), "wheel": np.zeros(n, dtype=np.int16),
        "device": (np.arange(n) % 50 == 0).astype(np.uint16),  # device 1 = rare 2nd mouse
    })


def test_recorder_with_recorded_backend(tmp_path):
    df = _events()
    backend = RecordedFileBackend(df)
    rec = Recorder(tmp_path / "s", backend, NullContext("deadlock.exe"), exe="deadlock.exe",
                   flush_interval_s=0.01, part_interval_s=0.02, context_hz=50,
                   anchor_interval_s=0.01)
    rec.start()
    assert backend.wait(10)
    time.sleep(0.1)
    stats = rec.stop()
    assert stats.n_events == df.height and stats.dropped == 0
    s = load_session(tmp_path / "s")
    assert s.mouse.height == df.height
    assert s.mouse["dx"].to_list() == df["dx"].to_list()
    assert s.anchors.height >= 2
    assert s.context is not None and s.context.height > 0
    assert s.meta["exe"] == "deadlock.exe" and s.meta["n_events"] == df.height
    assert s.primary_device() == 0
    assert not (tmp_path / "s" / "parts").exists()
    # wall clock mapping is monotonic and roughly 1 s per 1e6 us
    w = s.wall_time_s(np.array([0, 1_000_000]) + int(s.mouse["t_us"][0]))
    assert 0.9 < w[1] - w[0] < 1.1


def test_crashed_session_parts_are_merged(tmp_path):
    d = tmp_path / "s"
    (d / "parts").mkdir(parents=True)
    df = _events(100).cast({"dx": pl.Int32, "dy": pl.Int32})
    df[:50].write_parquet(d / "parts" / "mouse-00000.parquet")
    df[50:].write_parquet(d / "parts" / "mouse-00001.parquet")
    merge_parts(d)
    assert pl.read_parquet(d / "mouse.parquet").height == 100


def test_write_session_anchors(tmp_path):
    meta = write_session(tmp_path / "s", _events(30_000), 1_700_000_000.0)
    s = load_session(tmp_path / "s")
    assert abs(meta["ended_at"] - meta["started_at"] - 29.999) < 1e-6
    assert abs(s.wall_time_s(np.array([0]))[0] - 1_700_000_000.0) < 1e-3


def test_process_watcher_start_stop_with_grace():
    running = [set()]
    log = []
    w = ProcessWatcher(["Deadlock.exe"], lambda e: log.append(("start", e)),
                       lambda e: log.append(("stop", e)), lister=lambda: running[0])
    w.poll()
    running[0] = {"deadlock.exe", "steam.exe"}
    w.poll()
    w.poll()
    running[0] = {"steam.exe"}
    w.poll()  # one miss: still running (grace)
    assert log == [("start", "deadlock.exe")]
    w.poll()
    assert log == [("start", "deadlock.exe"), ("stop", "deadlock.exe")]
