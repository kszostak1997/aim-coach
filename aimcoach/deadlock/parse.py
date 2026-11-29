"""boon demo -> Parquet. Parsed output is kept; the raw .dem is deleted after 7 days.

Output directory layout::

    meta.json            match_id, tick_rate, boon version, game start tick, map, build
    player_ticks.parquet tick, steam_id, hero_id, x, y, z, pitch, yaw, health, is_alive, ...
    damage.parquet       all damage events
    players.parquet      player_name, steam_id, hero_id, team_num, ...
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

import polars as pl

log = logging.getLogger(__name__)

TICK_COLUMNS = ["tick", "steam_id", "hero_id", "x", "y", "z", "pitch", "yaw", "health",
                "max_health", "is_alive", "ammo_fraction", "lifestate", "level"]


class DemoParseError(Exception):
    """The demo could not be parsed. Usually a Deadlock patch the pinned boon does not know."""


def boon_version() -> str:
    try:
        return metadata.version("boon-deadlock")
    except metadata.PackageNotFoundError:
        return "not installed"


def update_hint() -> str:
    return (
        f"boon-deadlock {boon_version()} could not read this replay. Deadlock was probably "
        "patched. Update the parser with `uv lock --upgrade-package boon-deadlock && uv sync` "
        "(and bump the pin in pyproject.toml), then press Retry on the match. Mouse-only stats "
        "are still available meanwhile."
    )


@dataclass
class ParsedMatch:
    dir: Path
    meta: dict
    player_ticks: pl.DataFrame
    damage: pl.DataFrame
    players: pl.DataFrame

    @property
    def tick_rate(self) -> float:
        return float(self.meta["tick_rate"])


def _default_demo_factory(path: str) -> Any:
    from boon import Demo

    return Demo(path, preload=False)


def parse_demo(dem_path: Path, out_dir: Path,
               demo_factory: Callable[[str], Any] = _default_demo_factory) -> ParsedMatch:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        demo = demo_factory(str(dem_path))
        demo.load("player_ticks", "damage")
        ticks = demo.player_ticks
        damage = demo.damage
        players = demo.players
        meta = {
            "match_id": _safe(lambda: demo.match_id),
            "tick_rate": demo.tick_rate,
            "game_start_tick": _safe(lambda: demo.game_start_tick),
            "game_over_tick": _safe(lambda: demo.game_over_tick),
            "total_ticks": _safe(lambda: demo.total_ticks),
            "map_name": _safe(lambda: demo.map_name),
            "build": _safe(lambda: demo.build),
            "boon_version": boon_version(),
            "source": str(dem_path),
        }
    except Exception as e:  # boon raises several types; all mean "cannot use this demo"
        raise DemoParseError(f"{update_hint()} ({type(e).__name__}: {e})") from e

    cols = [c for c in TICK_COLUMNS if c in ticks.columns]
    missing = {"tick", "steam_id", "pitch", "yaw"} - set(cols)
    if missing:
        raise DemoParseError(f"{update_hint()} (player_ticks lacks columns {sorted(missing)})")
    ticks = ticks.select(cols)
    ticks.write_parquet(out_dir / "player_ticks.parquet")
    damage.write_parquet(out_dir / "damage.parquet")
    players.write_parquet(out_dir / "players.parquet")
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2, default=str), "utf-8")
    return ParsedMatch(out_dir, meta, ticks, damage, players)


def load_parsed(out_dir: Path) -> ParsedMatch:
    out_dir = Path(out_dir)
    meta = json.loads((out_dir / "meta.json").read_text("utf-8"))
    return ParsedMatch(out_dir, meta, pl.read_parquet(out_dir / "player_ticks.parquet"),
                       pl.read_parquet(out_dir / "damage.parquet"),
                       pl.read_parquet(out_dir / "players.parquet"))


def _safe(fn: Callable[[], Any]) -> Any:
    try:
        v = fn()
        return v() if callable(v) else v
    except Exception:
        return None


def my_ticks(parsed: ParsedMatch, account_id: int) -> pl.DataFrame:
    """Rows for the local player. boon documents ``steam_id`` as a Steam id; accept both the
    64-bit id and the 32-bit account id (UNVERIFIED which one boon emits)."""
    from .steam import steamid3_to_64

    ids = [int(account_id), steamid3_to_64(account_id)]
    return parsed.player_ticks.filter(pl.col("steam_id").is_in(ids)).sort("tick")
