"""Replay auto-fetch building blocks (files + HTTP only).

Flow (driven by aimcoach.jobs):
1. session ends -> wait ``fetch_delay_s`` (replays are not available right away)
2. account id from loginusers.vdf -> match history -> matches overlapping the session
3. salts: Steam's HTTP cache first, then the API
4. download .dem.bz2 from Valve -> decompress -> parse -> sync
5. fallback: Deadlock's own replay folder (polled by ReplayFolderWatcher)
"""

from __future__ import annotations

import bz2
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import DEADLOCK_APP_ID
from .api import USER_AGENT, HistoryMatch, NotFound, ServerError

log = logging.getLogger(__name__)

DEMO_MAGIC = b"PBDEMS2\x00"
# Average Deadlock match is ~30-40 min; used when history gives no duration.
DEFAULT_MATCH_LEN_S = 45 * 60


# ---- 3. which matches belong to a session ----------------------------------------------------
def matches_in_session(history: Iterable[HistoryMatch], session_start: float,
                       session_end: float, slack_s: float = 300) -> list[HistoryMatch]:
    out = []
    for m in history:
        start = m.start_time
        end = m.end_time or start + DEFAULT_MATCH_LEN_S
        if start <= session_end + slack_s and end >= session_start - slack_s:
            out.append(m)
    return sorted(out, key=lambda m: m.start_time)


# ---- 4. salts from Steam's HTTP cache --------------------------------------------------------
_URL_RE = re.compile(
    rb"replay(\d+)\.valve\.net/" + str(DEADLOCK_APP_ID).encode() + rb"/(\d+)_(\d+)\.dem\.bz2"
)


@dataclass(frozen=True)
class CachedSalt:
    match_id: int
    cluster_id: int
    replay_salt: int
    source: Path

    @property
    def url(self) -> str:
        return (f"http://replay{self.cluster_id}.valve.net/{DEADLOCK_APP_ID}/"
                f"{self.match_id}_{self.replay_salt}.dem.bz2")


def steam_cache_dirs(steam_path: Path | None) -> list[Path]:
    """Candidate cache locations. UNVERIFIED which one (if any) holds replay URLs; all are
    scanned read-only. Steam's own CEF cache and its HTTP cache are the usual suspects."""
    dirs: list[Path] = []
    if steam_path:
        dirs += [steam_path / "appcache" / "httpcache", steam_path / "config" / "htmlcache",
                 steam_path / "htmlcache"]
    if la := os.environ.get("LOCALAPPDATA"):
        dirs += [Path(la) / "Steam" / "htmlcache"]
    return [d for d in dirs if d.is_dir()]


def scan_steam_cache(dirs: Iterable[Path], *, max_age_days: float = 14,
                     max_file_bytes: int = 64 << 20, max_files: int = 50_000
                     ) -> dict[int, CachedSalt]:
    found: dict[int, CachedSalt] = {}
    cutoff = time.time() - max_age_days * 86400
    n = 0
    for d in dirs:
        for root, _, files in os.walk(d):
            for name in files:
                n += 1
                if n > max_files:
                    return found
                p = Path(root) / name
                try:
                    st = p.stat()
                    if st.st_mtime < cutoff or st.st_size > max_file_bytes:
                        continue
                    data = p.read_bytes()
                except OSError:
                    continue
                for m in _URL_RE.finditer(data):
                    cs = CachedSalt(int(m.group(2)), int(m.group(1)), int(m.group(3)), p)
                    found[cs.match_id] = cs
    return found


# ---- 6. download + decompress ----------------------------------------------------------------
def decompress_bz2(src: Path, dst: Path) -> Path:
    tmp = dst.with_suffix(dst.suffix + ".part")
    with bz2.open(src, "rb") as fi, open(tmp, "wb") as fo:
        shutil.copyfileobj(fi, fo, 1 << 20)
    check_demo(tmp)
    tmp.replace(dst)
    return dst


def check_demo(path: Path) -> None:
    with open(path, "rb") as f:
        head = f.read(8)
    if head != DEMO_MAGIC:
        raise ValueError(f"{path.name} is not a Source 2 demo (header {head!r})")


def download_replay(url: str, dest_dem: Path, client: httpx.Client | None = None) -> Path:
    """Download a .dem.bz2 and decompress it to ``dest_dem``."""
    dest_dem.parent.mkdir(parents=True, exist_ok=True)
    bz = dest_dem.with_suffix(".dem.bz2.part")
    own = client is None
    client = client or httpx.Client(timeout=120, follow_redirects=True)
    try:
        with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as r:
            if r.status_code == 404:
                raise NotFound(f"replay not on Valve's server (yet or anymore): {url}")
            if r.status_code >= 400:
                raise ServerError(f"HTTP {r.status_code} downloading {url}")
            with open(bz, "wb") as f:
                f.writelines(r.iter_bytes(1 << 20))
    except httpx.TransportError as e:
        raise ServerError(f"network error downloading replay: {e}") from e
    finally:
        if own:
            client.close()
    try:
        return decompress_bz2(bz, dest_dem)
    finally:
        bz.unlink(missing_ok=True)


# ---- 7. local replay folder ------------------------------------------------------------------
_LOCAL_RE = re.compile(r"^(\d{6,})[^\\/]*\.dem(\.bz2)?$", re.IGNORECASE)


def find_local_replays(folders: Iterable[Path]) -> dict[int, Path]:
    out: dict[int, Path] = {}
    for d in folders:
        if not d.is_dir():
            continue
        for p in d.iterdir():
            m = _LOCAL_RE.match(p.name)
            if m and p.is_file():
                mid = int(m.group(1))
                if mid not in out or p.suffix == ".dem":
                    out[mid] = p
    return out


def import_local_replay(src: Path, dest_dem: Path) -> Path:
    dest_dem.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() == ".bz2":
        return decompress_bz2(src, dest_dem)
    check_demo(src)
    shutil.copyfile(src, dest_dem)
    return dest_dem


class ReplayFolderWatcher:
    """Polls replay folders and reports demos it has not seen before."""

    def __init__(self, folders: Callable[[], list[Path]], on_new: Callable[[int, Path], None],
                 interval_s: float = 30):
        self.folders = folders
        self.on_new = on_new
        self.interval_s = interval_s
        self.seen: dict[int, float] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._primed = False

    def poll(self) -> list[int]:
        new = []
        for mid, p in find_local_replays(self.folders()).items():
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if self.seen.get(mid) != mtime:
                self.seen[mid] = mtime
                new.append(mid)
                self.on_new(mid, p)
        return new

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception:
                log.exception("replay folder poll failed")
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="aimcoach-replays", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


# ---- disk hygiene ----------------------------------------------------------------------------
def cleanup_demos(demos_dir: Path, keep_days: float = 7, now: float | None = None) -> list[Path]:
    """Delete raw .dem files older than ``keep_days``; parsed Parquet is kept."""
    now = time.time() if now is None else now
    removed = []
    if not demos_dir.is_dir():
        return removed
    for p in demos_dir.glob("*.dem*"):
        try:
            if now - p.stat().st_mtime > keep_days * 86400:
                p.unlink()
                removed.append(p)
        except OSError:
            pass
    return removed
