"""Steam install discovery and account id (reads Steam's own config files only)."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import DEADLOCK_APP_ID

STEAMID64_BASE = 76561197960265728


def steamid64_to_3(steamid64: int) -> int:
    """SteamID64 -> SteamID3 account id (what deadlock-api and demos call account_id)."""
    steamid64 = int(steamid64)
    if steamid64 < STEAMID64_BASE:
        raise ValueError(f"not a SteamID64: {steamid64}")
    return steamid64 - STEAMID64_BASE


def steamid3_to_64(account_id: int) -> int:
    return int(account_id) + STEAMID64_BASE


# ---- VDF (Valve KeyValues text) ------------------------------------------------------------
_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])|(//[^\n]*)')


def parse_vdf(text: str) -> dict:
    """Minimal KeyValues text parser (quoted keys/values, nested braces, // comments)."""
    root: dict = {}
    stack = [root]
    key: str | None = None
    for m in _TOKEN.finditer(text):
        s, brace, comment = m.groups()
        if comment is not None:
            continue
        if brace == "{":
            child: dict = {}
            stack[-1][key if key is not None else ""] = child
            stack.append(child)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        else:
            s = s.replace('\\"', '"').replace("\\\\", "\\")
            if key is None:
                key = s
            else:
                stack[-1][key] = s
                key = None
    return root


def _ci_get(d: dict, key: str):
    for k, v in d.items():
        if k.lower() == key.lower():
            return v
    return None


# ---- Steam install ---------------------------------------------------------------------------
def find_steam_path(override: str = "") -> Path | None:
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                candidates.append(Path(winreg.QueryValueEx(k, "SteamPath")[0]))
        except OSError:
            pass
        for env in ("ProgramFiles(x86)", "ProgramFiles"):
            if v := os.environ.get(env):
                candidates.append(Path(v) / "Steam")
    else:
        home = Path.home()
        candidates += [home / ".steam" / "steam", home / ".local" / "share" / "Steam",
                       home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]
    for c in candidates:
        if (c / "config").is_dir() or (c / "steamapps").is_dir():
            return c
    return None


@dataclass
class SteamAccount:
    steamid64: int
    account_id: int
    account_name: str
    persona_name: str
    most_recent: bool
    timestamp: int


def read_login_users(steam_path: Path) -> list[SteamAccount]:
    path = Path(steam_path) / "config" / "loginusers.vdf"
    data = parse_vdf(path.read_text(encoding="utf-8", errors="replace"))
    users = _ci_get(data, "users") or {}
    out = []
    for sid, info in users.items():
        if not isinstance(info, dict) or not sid.isdigit():
            continue
        out.append(SteamAccount(
            steamid64=int(sid),
            account_id=steamid64_to_3(int(sid)),
            account_name=_ci_get(info, "AccountName") or "",
            persona_name=_ci_get(info, "PersonaName") or "",
            most_recent=(_ci_get(info, "MostRecent") or "0") == "1",
            timestamp=int(_ci_get(info, "Timestamp") or 0),
        ))
    return out


def current_account(steam_path: Path) -> SteamAccount | None:
    """The account marked MostRecent, else the one with the newest login timestamp."""
    users = read_login_users(steam_path)
    if not users:
        return None
    recent = [u for u in users if u.most_recent]
    return recent[0] if recent else max(users, key=lambda u: u.timestamp)


def library_folders(steam_path: Path) -> list[Path]:
    libs = [Path(steam_path)]
    vdf = Path(steam_path) / "steamapps" / "libraryfolders.vdf"
    if vdf.exists():
        data = parse_vdf(vdf.read_text(encoding="utf-8", errors="replace"))
        folders = _ci_get(data, "libraryfolders") or {}
        for v in folders.values():
            if isinstance(v, dict) and (p := _ci_get(v, "path")):
                lp = Path(p)
                if lp not in libs:
                    libs.append(lp)
    return libs


def find_deadlock_install(steam_path: Path) -> Path | None:
    for lib in library_folders(steam_path):
        manifest = lib / "steamapps" / f"appmanifest_{DEADLOCK_APP_ID}.acf"
        if manifest.exists():
            info = _ci_get(parse_vdf(manifest.read_text(errors="replace")), "AppState") or {}
            installdir = _ci_get(info, "installdir") or "Deadlock"
            return lib / "steamapps" / "common" / installdir
        guess = lib / "steamapps" / "common" / "Deadlock"
        if guess.is_dir():
            return guess
    return None


def replay_folder_candidates(steam_path: Path | None, override: str = "") -> list[Path]:
    """Where Deadlock might store downloaded replays.

    UNVERIFIED: the exact folder has not been confirmed on a real install yet; these are the
    Source 2 conventions (``game/<mod>/replays``). The Settings page lets you set it.
    """
    out: list[Path] = []
    if override:
        out.append(Path(override))
    if steam_path:
        inst = find_deadlock_install(steam_path)
        if inst:
            out += [inst / "game" / "citadel" / "replays", inst / "game" / "citadel" / "demos"]
    return out
