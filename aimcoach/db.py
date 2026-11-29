"""SQLite storage: sessions, matches, a durable job queue and a small key/value table.

One connection per thread (``Database.connect()``); WAL mode so the web server can read while the
worker writes.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,          -- unix seconds
    ended_at REAL,
    exe TEXT,
    backend TEXT,
    path TEXT NOT NULL,
    n_events INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'recording'   -- recording|recorded|fetching|done
);

CREATE TABLE IF NOT EXISTS matches (
    match_id INTEGER PRIMARY KEY,
    session_id TEXT REFERENCES sessions(id),
    start_time REAL,                   -- unix seconds, from match history or demo
    duration_s REAL,
    hero_id INTEGER,
    source TEXT,                       -- api|replay_folder|manual
    status TEXT NOT NULL DEFAULT 'pending',
        -- pending|downloading|downloaded|parsed|synced|mouse_only|error
    error TEXT,
    demo_path TEXT,
    parsed_dir TEXT,
    sync_offset_s REAL,                -- demo_time = mouse_time + offset
    sync_peak REAL,
    deg_per_count REAL,
    est_sensitivity REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    dedupe_key TEXT UNIQUE,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued|running|done|failed|dead
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 6,
    run_after REAL NOT NULL,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(status, run_after);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Backoff schedule (seconds) for retryable failures: 5 min, 15 min, 45 min, 2 h, 6 h, 12 h.
BACKOFF = [300, 900, 2700, 7200, 21600, 43200]


@dataclass
class Job:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        return c

    # ---- key/value -------------------------------------------------------------------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        with self.connect() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        with self.connect() as c:
            c.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    # ---- sessions --------------------------------------------------------------------------
    def add_session(self, sid: str, started_at: float, path: str, exe: str, backend: str) -> None:
        with self.connect() as c:
            c.execute(
                "INSERT OR IGNORE INTO sessions(id, started_at, path, exe, backend) "
                "VALUES(?,?,?,?,?)",
                (sid, started_at, path, exe, backend),
            )

    def finish_session(self, sid: str, ended_at: float, n_events: int) -> None:
        with self.connect() as c:
            c.execute(
                "UPDATE sessions SET ended_at=?, n_events=?, status='recorded' WHERE id=?",
                (ended_at, n_events, sid),
            )

    def set_session_status(self, sid: str, status: str) -> None:
        with self.connect() as c:
            c.execute("UPDATE sessions SET status=? WHERE id=?", (status, sid))

    def get_session(self, sid: str) -> sqlite3.Row | None:
        with self.connect() as c:
            return c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()

    def list_sessions(self, limit: int = 100) -> list[sqlite3.Row]:
        with self.connect() as c:
            return c.execute(
                "SELECT * FROM sessions ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()

    # ---- matches ---------------------------------------------------------------------------
    def upsert_match(self, match_id: int, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        updates = ", ".join(f"{k}=COALESCE(excluded.{k}, {k})" for k in fields)
        with self.connect() as c:
            c.execute(
                f"INSERT INTO matches(match_id, {cols}) VALUES(?, {marks}) "
                f"ON CONFLICT(match_id) DO UPDATE SET {updates}",
                (match_id, *fields.values()),
            )

    def update_match(self, match_id: int, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        with self.connect() as c:
            c.execute(f"UPDATE matches SET {sets} WHERE match_id=?", (*fields.values(), match_id))

    def get_match(self, match_id: int) -> sqlite3.Row | None:
        with self.connect() as c:
            return c.execute("SELECT * FROM matches WHERE match_id=?", (match_id,)).fetchone()

    def list_matches(self, limit: int = 200) -> list[sqlite3.Row]:
        with self.connect() as c:
            return c.execute(
                "SELECT m.*, s.started_at AS session_started_at FROM matches m "
                "LEFT JOIN sessions s ON s.id = m.session_id "
                "ORDER BY COALESCE(m.start_time, s.started_at) DESC LIMIT ?",
                (limit,),
            ).fetchall()

    # ---- job queue -------------------------------------------------------------------------
    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        delay_s: float = 0,
        dedupe_key: str | None = None,
        max_attempts: int = 6,
    ) -> int | None:
        """Add a job. With ``dedupe_key``, a job that is still queued/running is not duplicated."""
        now = time.time()
        with self.connect() as c:
            if dedupe_key:
                row = c.execute(
                    "SELECT id, status FROM jobs WHERE dedupe_key=?", (dedupe_key,)
                ).fetchone()
                if row and row["status"] in ("queued", "running"):
                    return row["id"]
                if row:  # finished earlier: re-arm it
                    c.execute(
                        "UPDATE jobs SET status='queued', attempts=0, run_after=?, payload=?, "
                        "last_error=NULL, updated_at=? WHERE id=?",
                        (now + delay_s, json.dumps(payload), now, row["id"]),
                    )
                    return row["id"]
            cur = c.execute(
                "INSERT INTO jobs(kind, payload, dedupe_key, run_after, max_attempts, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                (kind, json.dumps(payload), dedupe_key, now + delay_s, max_attempts, now, now),
            )
            return cur.lastrowid

    def claim(self, now: float | None = None) -> Job | None:
        now = time.time() if now is None else now
        with self.connect() as c:
            row = c.execute(
                "UPDATE jobs SET status='running', attempts=attempts+1, updated_at=? "
                "WHERE id = (SELECT id FROM jobs WHERE status='queued' AND run_after<=? "
                "ORDER BY run_after, id LIMIT 1) "
                "RETURNING id, kind, payload, attempts, max_attempts",
                (now, now),
            ).fetchone()
        if not row:
            return None
        return Job(row["id"], row["kind"], json.loads(row["payload"]), row["attempts"],
                   row["max_attempts"])

    def complete(self, job_id: int) -> None:
        with self.connect() as c:
            c.execute(
                "UPDATE jobs SET status='done', last_error=NULL, updated_at=? WHERE id=?",
                (time.time(), job_id),
            )

    def retry(self, job: Job, error: str, delay_s: float | None = None,
              count_attempt: bool = True) -> bool:
        """Reschedule a failed job. Returns False (and marks it dead) when attempts are used up.

        ``count_attempt=False`` is for waits that are not the job's fault (rate limits).
        """
        now = time.time()
        attempts = job.attempts if count_attempt else job.attempts - 1
        if attempts >= job.max_attempts:
            with self.connect() as c:
                c.execute(
                    "UPDATE jobs SET status='dead', last_error=?, updated_at=? WHERE id=?",
                    (error, now, job.id),
                )
            return False
        if delay_s is None:
            delay_s = BACKOFF[min(max(attempts - 1, 0), len(BACKOFF) - 1)]
        with self.connect() as c:
            c.execute(
                "UPDATE jobs SET status='queued', attempts=?, run_after=?, last_error=?, "
                "updated_at=? WHERE id=?",
                (attempts, now + delay_s, error, now, job.id),
            )
        return True

    def fail(self, job_id: int, error: str) -> None:
        with self.connect() as c:
            c.execute(
                "UPDATE jobs SET status='failed', last_error=?, updated_at=? WHERE id=?",
                (error, time.time(), job_id),
            )

    def recover_running(self) -> int:
        """After a crash/restart, jobs left 'running' go back to the queue."""
        with self.connect() as c:
            cur = c.execute(
                "UPDATE jobs SET status='queued', updated_at=? WHERE status='running'",
                (time.time(),),
            )
            return cur.rowcount

    def list_jobs(self, limit: int = 50) -> list[sqlite3.Row]:
        with self.connect() as c:
            return c.execute(
                "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
