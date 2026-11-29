"""Where AimCoach keeps its data.

Windows: %LOCALAPPDATA%\\AimCoach\\. Elsewhere (Linux development): $XDG_DATA_HOME/aimcoach or
~/.local/share/aimcoach. ``AIMCOACH_HOME`` overrides both (tests use it).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


def default_home() -> Path:
    if env := os.environ.get("AIMCOACH_HOME"):
        return Path(env)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "AimCoach"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "aimcoach"


@dataclass(frozen=True)
class Paths:
    home: Path

    @classmethod
    def default(cls) -> Paths:
        return cls(default_home())

    @property
    def db(self) -> Path:
        return self.home / "aimcoach.sqlite3"

    @property
    def settings(self) -> Path:
        return self.home / "settings.json"

    @property
    def sessions(self) -> Path:
        return self.home / "sessions"

    @property
    def demos(self) -> Path:
        return self.home / "demos"

    @property
    def matches(self) -> Path:
        return self.home / "matches"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    def session_dir(self, session_id: str) -> Path:
        return self.sessions / session_id

    def match_dir(self, match_id: int) -> Path:
        return self.matches / str(match_id)

    def ensure(self) -> Paths:
        for p in (self.home, self.sessions, self.demos, self.matches, self.logs):
            p.mkdir(parents=True, exist_ok=True)
        return self
