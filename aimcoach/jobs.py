"""Durable pipeline: session -> match list -> replay -> parse -> sync.

Each step is a job in SQLite, so a crash, reboot or rate limit only delays work. Handlers are
idempotent; a job can be re-run safely.
"""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import polars as pl

from .capture.recorder import load_session
from .config import Settings
from .db import Database, Job
from .deadlock import fetch, steam
from .deadlock.api import (
    KEY_LIMITS,
    NO_KEY_LIMITS,
    ApiDisabled,
    ApiError,
    DeadlockApi,
    RateLimited,
    RateLimiter,
)
from .deadlock.parse import DemoParseError, load_parsed, my_ticks, parse_demo
from .deadlock.sync import SyncError, sync
from .paths import Paths

log = logging.getLogger(__name__)

MIN_SYNC_PEAK = 0.6


class Permanent(Exception):
    """Do not retry this job."""


@dataclass
class Pipeline:
    db: Database
    paths: Paths
    settings: Callable[[], Settings]
    http: httpx.Client | None = None
    demo_factory: Callable[[str], Any] | None = None
    api_override: DeadlockApi | None = None
    on_match_ready: Callable[[int], None] | None = None
    handlers: dict[str, Callable[[dict], None]] = field(init=False)

    def __post_init__(self) -> None:
        self.handlers = {
            "fetch_session": self.fetch_session,
            "download_replay": self.download_replay,
            "import_local": self.import_local,
            "parse_demo": self.parse_demo,
            "sync_match": self.sync_match,
            "cleanup": self.cleanup,
        }

    # ---- helpers ---------------------------------------------------------------------------
    def api(self) -> DeadlockApi:
        if self.api_override is not None:
            return self.api_override
        s = self.settings()
        limiter = RateLimiter(
            KEY_LIMITS if s.deadlock_api_key else NO_KEY_LIMITS,
            load=lambda k: self.db.kv_get(f"ratelimit:{k}"),
            save=lambda k, v: self.db.kv_set(f"ratelimit:{k}", v),
        )
        return DeadlockApi(s.deadlock_api_base, api_key=s.deadlock_api_key,
                           enabled=s.share_steam_id, limiter=limiter, client=self.http)

    def steam_path(self) -> Path | None:
        return steam.find_steam_path(self.settings().steam_path)

    def account_id(self) -> int:
        s = self.settings()
        if s.steam_account_id:
            return int(s.steam_account_id)
        sp = self.steam_path()
        if not sp:
            raise Permanent("Steam installation not found; set it in Settings")
        acct = steam.current_account(sp)
        if not acct:
            raise Permanent("no Steam account in config/loginusers.vdf")
        return acct.account_id

    def replay_folders(self) -> list[Path]:
        return steam.replay_folder_candidates(self.steam_path(), self.settings().replay_folder)

    def demo_path(self, match_id: int) -> Path:
        return self.paths.demos / f"{match_id}.dem"

    # ---- handlers --------------------------------------------------------------------------
    def fetch_session(self, p: dict) -> None:
        sid = p["session_id"]
        row = self.db.get_session(sid)
        if row is None:
            raise Permanent(f"unknown session {sid}")
        self.db.set_session_status(sid, "fetching")
        start, end = row["started_at"], row["ended_at"] or time.time()
        api = self.api()
        try:
            history = api.match_history(self.account_id(), force_refetch=p.get("force", False))
        except ApiDisabled:
            self._local_only(sid, start, end)
            return
        found = fetch.matches_in_session(history, start, end)
        if not found:
            if not p.get("force"):
                # History can lag behind; try once more with a forced refresh (1/h budget).
                self.db.enqueue("fetch_session", {"session_id": sid, "force": True},
                                delay_s=600, dedupe_key=f"fetch_session_force:{sid}")
            self._local_only(sid, start, end)
            return
        for m in found:
            existing = self.db.get_match(m.match_id)
            self.db.upsert_match(m.match_id, session_id=sid, start_time=m.start_time,
                                 duration_s=m.duration_s, hero_id=m.hero_id, source="api",
                                 status=existing["status"] if existing else "pending")
            if not existing or existing["status"] in ("pending", "mouse_only"):
                self.db.enqueue("download_replay", {"match_id": m.match_id},
                                dedupe_key=f"download:{m.match_id}")
        self.db.set_session_status(sid, "done")

    def _local_only(self, sid: str, start: float, end: float) -> None:
        """No API: use demos from the replay folder that were written during/after the session."""
        for mid, path in fetch.find_local_replays(self.replay_folders()).items():
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if start - 300 <= mtime <= end + 6 * 3600 and not self.db.get_match(mid):
                self.db.upsert_match(mid, session_id=sid, source="replay_folder",
                                     status="pending")
                self.db.enqueue("import_local", {"match_id": mid, "path": str(path)},
                                dedupe_key=f"import:{mid}")
        self.db.set_session_status(sid, "done")

    def download_replay(self, p: dict) -> None:
        mid = int(p["match_id"])
        dest = self.demo_path(mid)
        if dest.exists():
            self._downloaded(mid, dest)
            return
        self.db.update_match(mid, status="downloading", error=None)
        # 1. Deadlock's own replay folder (no network at all).
        local = fetch.find_local_replays(self.replay_folders()).get(mid)
        if local:
            fetch.import_local_replay(local, dest)
            self._downloaded(mid, dest)
            return
        # 2. Salts from Steam's HTTP cache, 3. else from the API.
        cached = fetch.scan_steam_cache(fetch.steam_cache_dirs(self.steam_path())).get(mid)
        url = cached.url if cached else self.api().salts(mid).replay_url()
        fetch.download_replay(url, dest, self.http)
        self._downloaded(mid, dest)

    def import_local(self, p: dict) -> None:
        mid = int(p["match_id"])
        dest = self.demo_path(mid)
        if not dest.exists():
            fetch.import_local_replay(Path(p["path"]), dest)
        if not self.db.get_match(mid):
            self.db.upsert_match(mid, source="replay_folder", status="pending")
        self._downloaded(mid, dest)

    def _downloaded(self, mid: int, dest: Path) -> None:
        self.db.update_match(mid, status="downloaded", demo_path=str(dest), error=None)
        self.db.enqueue("parse_demo", {"match_id": mid}, dedupe_key=f"parse:{mid}")

    def parse_demo(self, p: dict) -> None:
        mid = int(p["match_id"])
        dest = self.demo_path(mid)
        kw = {"demo_factory": self.demo_factory} if self.demo_factory else {}
        try:
            parsed = parse_demo(dest, self.paths.match_dir(mid), **kw)
        except DemoParseError as e:
            self.db.update_match(mid, status="error", error=str(e))
            raise Permanent(str(e)) from e
        self.db.update_match(mid, status="parsed", parsed_dir=str(parsed.dir))
        self.db.enqueue("sync_match", {"match_id": mid}, dedupe_key=f"sync:{mid}")

    def sync_match(self, p: dict) -> None:
        mid = int(p["match_id"])
        row = self.db.get_match(mid)
        parsed = load_parsed(self.paths.match_dir(mid))
        mine = my_ticks(parsed, self.account_id())
        if mine.height < 100:
            self.db.update_match(mid, status="mouse_only",
                                 error="your player was not found in this demo")
            return
        game_start = parsed.meta.get("game_start_tick") or 0
        t0_guess = None
        if row["start_time"]:
            t0_guess = float(row["start_time"]) - float(game_start) / parsed.tick_rate

        candidates = [row["session_id"]] if row["session_id"] else [
            s["id"] for s in self.db.list_sessions(limit=20)]
        best = None
        for sid in candidates:
            srow = self.db.get_session(sid)
            if not srow:
                continue
            try:
                res = self._sync_one(Path(srow["path"]), mine, parsed.tick_rate, t0_guess)
            except (SyncError, FileNotFoundError, ValueError) as e:
                log.info("sync %s with %s failed: %s", mid, sid, e)
                continue
            if best is None or res.peak > best[1].peak:
                best = (sid, res)
        if best is None or best[1].peak < MIN_SYNC_PEAK:
            peak = f" (best correlation {best[1].peak:.2f})" if best else ""
            self.db.update_match(mid, status="mouse_only",
                                 error=f"could not align the recording with the demo{peak}")
            return
        sid, res = best
        s = self.settings()
        self.db.update_match(
            mid, session_id=sid, status="synced", error=None,
            sync_offset_s=res.demo_t0_wall, sync_peak=res.peak,
            deg_per_count=res.deg_per_count, est_sensitivity=res.sensitivity(s.deadlock_yaw),
        )
        if self.on_match_ready:
            self.on_match_ready(mid)

    @staticmethod
    def _sync_one(session_dir: Path, mine: pl.DataFrame, tick_rate: float,
                  t0_guess: float | None):
        sess = load_session(session_dir)
        dev = sess.primary_device()
        mouse = sess.mouse.filter(pl.col("device") == dev) if dev is not None else sess.mouse
        wall = sess.wall_time_s(mouse["t_us"].to_numpy())
        alive = mine["is_alive"].to_numpy() if "is_alive" in mine.columns else None
        return sync(wall, mouse["dx"].to_numpy(), mine["tick"].to_numpy(),
                    mine["yaw"].to_numpy(), tick_rate, demo_alive=alive,
                    mouse_dy=mouse["dy"].to_numpy(), demo_pitch=mine["pitch"].to_numpy(),
                    t0_guess=t0_guess)

    def cleanup(self, p: dict) -> None:
        fetch.cleanup_demos(self.paths.demos, self.settings().demo_retention_days)

    # ---- running ---------------------------------------------------------------------------
    def run_job(self, job: Job) -> None:
        handler = self.handlers.get(job.kind)
        if handler is None:
            self.db.fail(job.id, f"unknown job kind {job.kind}")
            return
        try:
            handler(job.payload)
        except RateLimited as e:
            self.db.retry(job, str(e), delay_s=e.retry_after_s, count_attempt=False)
        except Permanent as e:
            self.db.fail(job.id, str(e))
        except ApiError as e:
            if not e.retryable or not self.db.retry(job, str(e)):
                self._give_up(job, str(e))
        except Exception as e:  # unexpected: retry with backoff, keep the traceback
            log.exception("job %s failed", job.kind)
            msg = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=5)}"
            if not self.db.retry(job, msg):
                self._give_up(job, msg)
        else:
            self.db.complete(job.id)

    def _give_up(self, job: Job, error: str) -> None:
        self.db.fail(job.id, error)
        if "match_id" in job.payload and job.kind in ("download_replay", "import_local"):
            short = error.splitlines()[0][:300]
            self.db.update_match(int(job.payload["match_id"]), status="mouse_only",
                                 error=f"replay unavailable after retries: {short}")

    def run_pending(self, max_jobs: int = 1000, now: float | None = None) -> int:
        n = 0
        while n < max_jobs and (job := self.db.claim(now)):
            self.run_job(job)
            n += 1
        return n


class Worker:
    """Background thread draining the job queue; schedules daily cleanup."""

    def __init__(self, pipeline: Pipeline, idle_s: float = 5.0):
        self.pipeline = pipeline
        self.idle_s = idle_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.pipeline.db.recover_running()
        self._thread = threading.Thread(target=self._run, name="aimcoach-worker", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        last_cleanup = 0.0
        while not self._stop.is_set():
            if time.time() - last_cleanup > 86400:
                self.pipeline.db.enqueue("cleanup", {}, dedupe_key="cleanup")
                last_cleanup = time.time()
            try:
                ran = self.pipeline.run_pending(max_jobs=20)
            except Exception:
                log.exception("worker loop error")
                ran = 0
            if not ran:
                self._stop.wait(self.idle_s)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)


def retry_match(db: Database, match_id: int) -> None:
    """User pressed Retry: start over from whatever stage is missing."""
    row = db.get_match(match_id)
    if row is None:
        return
    if row["parsed_dir"] and Path(row["parsed_dir"], "meta.json").exists():
        db.enqueue("sync_match", {"match_id": match_id}, dedupe_key=f"sync:{match_id}")
    elif row["demo_path"] and Path(row["demo_path"]).exists():
        db.enqueue("parse_demo", {"match_id": match_id}, dedupe_key=f"parse:{match_id}")
    else:
        db.enqueue("download_replay", {"match_id": match_id},
                   dedupe_key=f"download:{match_id}")
    db.update_match(match_id, status="pending", error=None)


