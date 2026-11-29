"""Align a mouse recording with a demo.

Cross-correlating the mouse's horizontal counts with the demo's per-tick yaw change gives the
time offset (and so which part of a multi-match session belongs to which match). Regressing
demo delta-yaw on counts at that offset gives the effective degrees per count, i.e. the real
in-game sensitivity times the yaw constant (community value 0.044 for Deadlock).

Conventions: Source yaw grows when turning left, mouse dx is positive moving right, so the
regression slope is negative; ``deg_per_count`` is reported as a positive number with
``yaw_sign`` keeping the sign.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class SyncResult:
    demo_t0_wall: float  # unix time of demo tick 0
    peak: float  # |normalized correlation| at the best lag, 0..1
    deg_per_count: float
    yaw_sign: int
    pitch_deg_per_count: float | None
    n_bins: int
    overlap_s: float
    bin_s: float

    def wall_to_tick(self, wall_s: np.ndarray, tick_rate: float) -> np.ndarray:
        return (np.asarray(wall_s) - self.demo_t0_wall) * tick_rate

    def sensitivity(self, yaw: float = 0.044) -> float:
        return self.deg_per_count / yaw


class SyncError(Exception):
    pass


def wrap_deg(a: np.ndarray) -> np.ndarray:
    return (np.asarray(a) + 180.0) % 360.0 - 180.0


def demo_rate(ticks: np.ndarray, angle: np.ndarray, alive: np.ndarray | None, step: int
              ) -> tuple[int, np.ndarray]:
    """Per-bin angle change on a uniform grid of ``step`` ticks. Returns (first_tick, deltas).
    Bins where the player is dead are zeroed (spectator camera is not mouse input)."""
    ticks = np.asarray(ticks, dtype=np.int64)
    angle = np.asarray(angle, dtype=np.float64)
    t0 = int(ticks[0])
    idx = (ticks - t0) // step
    n = int(idx[-1]) + 1
    grid = np.full(n, np.nan)
    grid[idx] = angle
    ok = ~np.isnan(grid)
    # Fill holes by carrying the last value forward so gaps produce one combined delta.
    filled = np.where(ok, grid, 0.0)
    last = np.maximum.accumulate(np.where(ok, np.arange(n), 0))
    filled = filled[last]
    d = np.zeros(n)
    d[1:] = wrap_deg(np.diff(filled))
    if alive is not None:
        a = np.zeros(n, dtype=bool)
        a[idx] = np.asarray(alive, dtype=bool)
        a[1:] &= a[:-1]  # both ends of the delta alive
        d[~a] = 0.0
    return t0, d


def mouse_rate(wall_s: np.ndarray, counts: np.ndarray, start: float, bin_s: float, n: int
               ) -> np.ndarray:
    """Sum counts into bins [start + i*bin_s, start + (i+1)*bin_s)."""
    i = np.floor((np.asarray(wall_s) - start) / bin_s).astype(np.int64)
    keep = (i >= 0) & (i < n)
    return np.bincount(i[keep], weights=np.asarray(counts, dtype=np.float64)[keep], minlength=n)


def _corr(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """c[L] = sum_k a[k] b[k+L] for L = -(len(a)-1) .. len(b)-1."""
    na, nb = len(a), len(b)
    n = 1 << int(np.ceil(np.log2(na + nb - 1)))
    r = np.fft.irfft(np.conj(np.fft.rfft(a, n)) * np.fft.rfft(b, n), n)
    return np.concatenate([r[n - (na - 1):], r[:nb]]) if na > 1 else r[:nb]


def normalized_xcorr(d: np.ndarray, m: np.ndarray, min_overlap: int
                     ) -> tuple[np.ndarray, np.ndarray]:
    """Normalized cross-correlation of demo ``d`` against mouse ``m`` over every lag L, where
    lag L means d[k] lines up with m[k+L]. Normalization uses only the overlapping samples, so
    partial overlaps are not penalized; lags with fewer than ``min_overlap`` overlapping
    samples are set to 0."""
    d = np.asarray(d, float)
    m = np.asarray(m, float)
    num = _corr(d, m)
    ed = _corr(d * d, np.ones_like(m))
    em = _corr(np.ones_like(d), m * m)
    ov = _corr(np.ones_like(d), np.ones_like(m))
    with np.errstate(invalid="ignore", divide="ignore"):
        r = num / np.sqrt(np.clip(ed, 1e-12, None) * np.clip(em, 1e-12, None))
    r[(ov < min_overlap - 0.5) | (ed < 1e-9) | (em < 1e-9)] = 0.0
    lags = np.arange(-(len(d) - 1), len(m))
    return lags, np.nan_to_num(r)


def _robust_slope(x: np.ndarray, y: np.ndarray) -> float:
    """Least squares through the origin, then refit without > 4 MAD outliers."""
    sel = x != 0
    x, y = x[sel], y[sel]
    if len(x) < 10:
        raise SyncError("not enough mouse motion to estimate deg/count")
    k = float(np.dot(x, y) / np.dot(x, x))
    for _ in range(2):
        res = y - k * x
        mad = np.median(np.abs(res - np.median(res))) * 1.4826 + 1e-9
        keep = np.abs(res) < 4 * mad
        if keep.sum() < 10:
            break
        k = float(np.dot(x[keep], y[keep]) / np.dot(x[keep], x[keep]))
    return k


def sync(
    mouse_wall_s: np.ndarray,
    mouse_dx: np.ndarray,
    demo_ticks: np.ndarray,
    demo_yaw: np.ndarray,
    tick_rate: float,
    *,
    demo_alive: np.ndarray | None = None,
    mouse_dy: np.ndarray | None = None,
    demo_pitch: np.ndarray | None = None,
    t0_guess: float | None = None,
    search_s: float = 900.0,
    min_overlap_s: float = 60.0,
) -> SyncResult:
    """Find the wall time of demo tick 0 and the effective deg/count.

    ``t0_guess`` (e.g. the API's match start time minus the demo's pre-game ticks) narrows the
    search to +/- ``search_s``; without it every lag is considered.
    """
    mouse_wall_s = np.asarray(mouse_wall_s, float)
    demo_ticks = np.asarray(demo_ticks, np.int64)
    if len(mouse_wall_s) < 10 or len(demo_ticks) < 10:
        raise SyncError("recording or demo is too short to sync")
    step = max(1, int(np.median(np.diff(demo_ticks))))
    bin_s = step / tick_rate
    first_tick, d = demo_rate(demo_ticks, demo_yaw, demo_alive, step)

    w0 = mouse_wall_s[0]
    nm = int(np.ceil((mouse_wall_s[-1] - w0) / bin_s)) + 1
    m = mouse_rate(mouse_wall_s, mouse_dx, w0, bin_s, nm)

    min_ov = max(10, int(min(min_overlap_s / bin_s, 0.5 * min(len(d), len(m)))))
    lags, r = normalized_xcorr(d, m, min_ov)
    # Lag L: demo delta k (the motion that *ends* at tick first_tick + k*step) lines up with
    # mouse bin k+L, which ends at w0 + (k+L+1)*bin_s. So wall(first_tick) = w0 + (L+1)*bin_s.
    t0_of_lag = w0 + (lags + 1) * bin_s - first_tick / tick_rate
    if t0_guess is not None:
        r = np.where(np.abs(t0_of_lag - t0_guess) <= search_s, r, 0.0)
    best = int(np.argmax(np.abs(r)))
    peak = float(abs(r[best]))
    if peak == 0.0:
        raise SyncError("no overlap between recording and demo in the search window")
    # Sub-bin refinement (parabola through the peak's neighbours).
    frac = 0.0
    if 0 < best < len(r) - 1:
        y0, y1, y2 = np.abs(r[best - 1 : best + 2])
        den = y0 - 2 * y1 + y2
        if den < 0:
            frac = float(np.clip(0.5 * (y0 - y2) / den, -0.5, 0.5))
    lag = int(lags[best])
    t0 = float(t0_of_lag[best] + frac * bin_s)

    # Regression on the aligned overlap.
    k0, k1 = max(0, -lag), min(len(d), nm - lag)
    dd = d[k0:k1]
    mm = m[k0 + lag : k1 + lag]
    slope = _robust_slope(mm, dd)

    pitch_dpc = None
    if mouse_dy is not None and demo_pitch is not None:
        _, dp = demo_rate(demo_ticks, demo_pitch, demo_alive, step)
        my = mouse_rate(mouse_wall_s, mouse_dy, w0, bin_s, nm)
        try:
            pitch_dpc = abs(_robust_slope(my[k0 + lag : k1 + lag], dp[k0:k1]))
        except SyncError:
            pitch_dpc = None

    return SyncResult(
        demo_t0_wall=t0,
        peak=peak,
        deg_per_count=abs(slope),
        yaw_sign=int(np.sign(slope)) or -1,
        pitch_deg_per_count=pitch_dpc,
        n_bins=int(k1 - k0),
        overlap_s=float((k1 - k0) * bin_s),
        bin_s=bin_s,
    )
