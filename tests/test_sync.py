import numpy as np
import pytest

from aimcoach.deadlock.sync import SyncError, normalized_xcorr, sync, wrap_deg


def _mouse(duration_s=600, hz=1000, seed=0):
    rng = np.random.default_rng(seed)
    n = duration_s * hz
    t = np.arange(n) / hz
    # Smooth random hand velocity (counts/s) with bursts, like real aim.
    v = np.convolve(rng.normal(0, 1, n), np.hanning(200), "same")
    v *= 4000 / np.std(v)
    v[rng.random(n) < 0.0] = 0
    dx = np.round(v / hz + rng.normal(0, 0.3, n)).astype(int)
    dy = np.round(0.4 * np.roll(dx, 37) + rng.normal(0, 0.3, n)).astype(int)
    return t, dx, dy


def _demo(t, dx, dy, *, t0_wall, w0, dpc, tick_rate=64, start_s=30, dur_s=400, noise=0.01):
    """Demo whose tick 0 is at wall time t0_wall; mouse sample i is at wall w0 + t[i]."""
    wall = w0 + t
    cum_yaw = np.concatenate([[0], np.cumsum(-dpc * dx)])
    cum_pitch = np.concatenate([[0], np.cumsum(dpc * dy)])
    ticks = np.arange(int(start_s * tick_rate), int((start_s + dur_s) * tick_rate))
    tick_wall = t0_wall + ticks / tick_rate
    j = np.searchsorted(wall, tick_wall, side="right")
    rng = np.random.default_rng(1)
    yaw = wrap_deg(90 + cum_yaw[j] + rng.normal(0, noise, len(j)))
    pitch = cum_pitch[j] * 0.0 + np.clip(cum_pitch[j], -89, 89)
    return ticks, yaw, pitch


def test_recovers_offset_and_deg_per_count():
    t, dx, dy = _mouse()
    w0 = 1_700_000_000.0
    t0 = w0 + 12.3456
    dpc = 0.044 * 0.75
    ticks, yaw, _pitch = _demo(t, dx, dy, t0_wall=t0, w0=w0, dpc=dpc)
    res = sync(w0 + t, dx, ticks, yaw, 64)
    assert res.peak > 0.9
    assert abs(res.demo_t0_wall - t0) < 1 / 64
    assert res.deg_per_count == pytest.approx(dpc, rel=0.01)
    assert res.yaw_sign == -1
    assert res.sensitivity(0.044) == pytest.approx(0.75, rel=0.01)


def test_guess_window_and_partial_overlap():
    t, dx, dy = _mouse(duration_s=300, seed=3)
    w0 = 1_700_000_000.0
    t0 = w0 - 100  # demo started before the recording: partial overlap
    ticks, yaw, _ = _demo(t, dx, dy, t0_wall=t0, w0=w0, dpc=0.033, start_s=60, dur_s=200)
    res = sync(w0 + t, dx, ticks, yaw, 64, t0_guess=t0 + 30, search_s=120)
    assert abs(res.demo_t0_wall - t0) < 1 / 64
    assert res.peak > 0.9


def test_unrelated_signals_have_low_peak():
    t, dx, _ = _mouse(duration_s=200, seed=5)
    t2, dx2, dy2 = _mouse(duration_s=200, seed=9)
    ticks, yaw, _ = _demo(t2, dx2, dy2, t0_wall=0.0, w0=0.0, dpc=0.033, start_s=10, dur_s=150)
    res = sync(t, dx, ticks, yaw, 64)
    assert res.peak < 0.3


def test_xcorr_lag_convention():
    rng = np.random.default_rng(0)
    m = rng.normal(size=500)
    d = m[100:300]
    lags, r = normalized_xcorr(d, m, 50)
    assert lags[np.argmax(r)] == 100
    assert r.max() == pytest.approx(1.0)


def test_too_short():
    with pytest.raises(SyncError):
        sync(np.arange(5.0), np.ones(5), np.arange(5), np.zeros(5), 64)
