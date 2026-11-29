"""User settings, stored as JSON next to the database."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

DEFAULT_GAME_EXES = ["deadlock.exe", "project8.exe"]


@dataclass
class Settings:
    # Privacy: when False, the SteamID3 is never sent to deadlock-api.com. Replays then only come
    # from the local replay folder, and everything else is mouse-only.
    share_steam_id: bool = True
    deadlock_api_key: str = ""
    deadlock_api_base: str = "https://api.deadlock-api.com"
    # Mouse / setup. Sensitivity is what is set in the game; deg/count = yaw * sens.
    dpi: int = 800
    deadlock_sensitivity: float = 0.0  # 0 = unknown, the sync step will estimate it
    deadlock_yaw: float = 0.044  # community value, verified by sync
    mousepad_width_cm: float = 45.0
    # Overrides for things auto-detected (blank = auto).
    steam_path: str = ""
    steam_account_id: int = 0  # SteamID3; 0 = read loginusers.vdf
    replay_folder: str = ""
    game_exes: list[str] = field(default_factory=lambda: list(DEFAULT_GAME_EXES))
    # Fetch timing.
    fetch_delay_s: int = 300  # replays are not available right away
    demo_retention_days: int = 7
    web_port: int = 8765

    @classmethod
    def load(cls, path: Path) -> Settings:
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in known})

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(path)

    @property
    def deg_per_count(self) -> float | None:
        if self.deadlock_sensitivity > 0:
            return self.deadlock_yaw * self.deadlock_sensitivity
        return None
