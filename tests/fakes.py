"""Shared synthetic data: a mouse recording and a matching fake boon Demo."""

import bz2

import numpy as np
import polars as pl

from aimcoach.deadlock.fetch import DEMO_MAGIC
from aimcoach.deadlock.steam import steamid3_to_64
from aimcoach.deadlock.sync import wrap_deg

ACCOUNT = 123456
TICK_RATE = 64


def mouse_events(duration_s=300, hz=1000, seed=0) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    n = duration_s * hz
    v = np.convolve(rng.normal(0, 1, n), np.hanning(200), "same")
    v *= 4000 / np.std(v)
    dx = np.round(v / hz + rng.normal(0, 0.3, n)).astype(np.int32)
    dy = np.round(np.roll(dx, 50) * 0.3).astype(np.int32)
    return pl.DataFrame({"t_us": np.arange(n, dtype=np.int64) * (1_000_000 // hz),
                         "dx": dx, "dy": dy, "buttons": np.zeros(n, np.uint16),
                         "wheel": np.zeros(n, np.int16), "device": np.zeros(n, np.uint16)})


def demo_ticks_for(mouse: pl.DataFrame, start_wall: float, t0_wall: float, dpc: float,
                   start_s: float, dur_s: float) -> pl.DataFrame:
    wall = start_wall + mouse["t_us"].to_numpy() / 1e6
    dx = mouse["dx"].to_numpy()
    dy = mouse["dy"].to_numpy()
    cy = np.concatenate([[0], np.cumsum(-dpc * dx)])
    cp = np.concatenate([[0], np.cumsum(dpc * dy)])
    ticks = np.arange(int(start_s * TICK_RATE), int((start_s + dur_s) * TICK_RATE))
    j = np.searchsorted(wall, t0_wall + ticks / TICK_RATE, side="right")
    me = pl.DataFrame({"tick": ticks, "steam_id": np.full(len(ticks), steamid3_to_64(ACCOUNT),
                                                          dtype=np.uint64),
                       "hero_id": 7, "x": 0.0, "y": 0.0, "z": 0.0,
                       "pitch": np.clip(cp[j], -89, 89), "yaw": wrap_deg(cy[j]),
                       "health": 500, "is_alive": True, "ammo_fraction": 1.0})
    other = me.with_columns(steam_id=pl.lit(steamid3_to_64(999), dtype=pl.UInt64),
                            yaw=pl.lit(0.0), pitch=pl.lit(0.0))
    return pl.concat([me, other])


class FakeDemo:
    def __init__(self, ticks: pl.DataFrame, match_id=555, game_start_tick=0, fail=False):
        self._ticks = ticks
        self.match_id = match_id
        self.tick_rate = TICK_RATE
        self.game_start_tick = game_start_tick
        self.game_over_tick = int(ticks["tick"].max())
        self.total_ticks = int(ticks["tick"].max())
        self.map_name = "street_test"
        self.build = 1
        self.fail = fail

    def load(self, *names):
        if self.fail:
            raise RuntimeError("unknown entity class (patched)")

    @property
    def player_ticks(self):
        return self._ticks

    @property
    def damage(self):
        return pl.DataFrame({"tick": [1], "damage": [10], "attacker_hero_id": [7],
                             "victim_hero_id": [8], "hitgroup_id": [1], "ability_id": [0]})

    @property
    def players(self):
        return pl.DataFrame({"steam_id": [steamid3_to_64(ACCOUNT), steamid3_to_64(999)],
                             "hero_id": [7, 8], "team_num": [2, 3]})


def fake_demo_bz2() -> bytes:
    return bz2.compress(DEMO_MAGIC + b"\x00" * 64)
