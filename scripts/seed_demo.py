"""Fill a throwaway AimCoach data folder with simulated Deadlock sessions, matches and jobs.

For previewing the dashboard without playing:

    uv run python scripts/seed_demo.py --home /tmp/aimcoach-demo
    uv run aimcoach --home /tmp/aimcoach-demo web

Everything here is made up; nothing is read from or sent to Steam or deadlock-api.
"""

from __future__ import annotations

import argparse
import random
import time
from pathlib import Path

from aimcoach.config import Settings
from aimcoach.db import Database
from aimcoach.paths import Paths

DPI = 800
TRUE_SENS = 1.05          # the "real" in-game sensitivity the sync step would measure
YAW = 0.044               # Deadlock degrees per count at sens 1.0


def seed(home: Path, n_days: int = 6, seed_: int = 7) -> None:
    rng = random.Random(seed_)
    paths = Paths(home).ensure()
    if paths.db.exists():
        paths.db.unlink()
    db = Database(paths.db)
    now = time.time()
    match_id = 51_204_000 + rng.randint(0, 900)

    # Evening play sessions over the last few days, 2-4 matches each.
    plan: list[tuple[float, float, str]] = []  # (start, duration, status)
    for day in range(n_days, 0, -1):
        start = now - day * 86400 + rng.uniform(-1800, 1800) - 4 * 3600
        for _ in range(rng.randint(2, 4)):
            dur = rng.uniform(24, 41) * 60
            plan.append((start, dur, "synced"))
            start += dur + rng.uniform(180, 600)
    # Sprinkle in the failure modes the UI has to show.
    plan[2] = (*plan[2][:2], "mouse_only")
    plan[7] = (*plan[7][:2], "error")
    # Today: one finished match still being processed, one being downloaded, one live session.
    t = now - 3 * 3600
    plan += [(t, 33 * 60, "parsed"), (t + 36 * 60, 29 * 60, "downloading")]
    t_last = t + 36 * 60 + 29 * 60 + 240
    plan.append((t_last, 31 * 60, "pending"))

    for start, dur, status in plan:
        match_id += rng.randint(3_000, 40_000)
        sid = time.strftime("%Y%m%d-%H%M%S", time.localtime(start - 60))
        n_events = int(dur * rng.uniform(380, 620))  # ~1 kHz mouse, moving ~half the time
        db.add_session(sid, start - 60, str(paths.home / "sessions" / f"{sid}.parquet"),
                       "deadlock.exe", "raw_input")
        db.finish_session(sid, start + dur + 20, n_events)
        db.set_session_status(sid, "done" if status not in ("pending",) else "fetching")
        fields = dict(session_id=sid, start_time=start, duration_s=dur,
                      hero_id=rng.choice([1, 2, 6, 7, 13, 15, 25]), source="api", status=status)
        if status in ("synced",):
            sens = TRUE_SENS * rng.gauss(1, 0.004)
            fields.update(
                demo_path=str(paths.home / "demos" / f"{match_id}.dem"),
                parsed_dir=str(paths.home / "parsed" / str(match_id)),
                sync_offset_s=rng.uniform(-62, -38), sync_peak=min(0.99, rng.gauss(0.955, 0.02)),
                deg_per_count=YAW * sens, est_sensitivity=sens)
        elif status == "parsed":
            fields.update(demo_path=str(paths.home / "demos" / f"{match_id}.dem"),
                          parsed_dir=str(paths.home / "parsed" / str(match_id)))
        elif status == "mouse_only":
            fields.update(error="No replay after 6 attempts (match history had no salts). "
                                "Analysed from mouse input only.")
        elif status == "error":
            fields.update(error="sync: correlation peak 0.41 < 0.80 (mouse and demo yaw don't "
                                "line up; was the recording paused mid-match?)")
        db.upsert_match(match_id, **fields)

        # Matching job history.
        if status in ("synced", "parsed", "mouse_only", "error"):
            db.enqueue("fetch_session", {"session_id": sid}, dedupe_key=f"fetch:{sid}")
            j = db.claim(now + 10**6)
            db.complete(j.id)
        if status == "synced":
            for kind in ("download", "parse", "sync"):
                db.enqueue(kind, {"match_id": match_id}, dedupe_key=f"{kind}:{match_id}")
                db.complete(db.claim(now + 10**6).id)
        elif status == "parsed":
            db.enqueue("sync", {"match_id": match_id}, dedupe_key=f"sync:{match_id}", delay_s=20)
        elif status == "downloading":
            db.enqueue("download", {"match_id": match_id}, dedupe_key=f"download:{match_id}")
            j = db.claim(now + 10**6)
            db.retry(j, "HTTP 503 from replay183.valve.net (replay not uploaded yet)", 300)
        elif status == "mouse_only":
            db.enqueue("download", {"match_id": match_id}, dedupe_key=f"download:{match_id}",
                       max_attempts=6)
            for _ in range(6):
                j = db.claim(now + 10**6)
                if not db.retry(j, "salts: 404 match not found in salts endpoint", 0):
                    break
        elif status == "error":
            db.enqueue("sync", {"match_id": match_id}, dedupe_key=f"sync:{match_id}")
            db.fail(db.claim(now + 10**6).id, fields["error"])
        elif status == "pending":
            db.enqueue("fetch_session", {"session_id": sid}, dedupe_key=f"fetch:{sid}",
                       delay_s=240)
        # Finished jobs happened when the replay became available, not now.
        done_at = start + dur + 300 + rng.uniform(0, 600)
        with db.connect() as c:
            c.execute("UPDATE jobs SET run_after=?, updated_at=? WHERE status IN "
                      "('done','failed','dead') AND (payload LIKE ? OR payload LIKE ?)",
                      (done_at, done_at, f'%"{sid}"%', f"%{match_id}%"))

    # One live session that is still recording right now.
    sid = time.strftime("%Y%m%d-%H%M%S", time.localtime(now - 14 * 60))
    db.add_session(sid, now - 14 * 60, str(paths.home / "sessions" / f"{sid}.parquet"),
                   "deadlock.exe", "raw_input")
    with db.connect() as c:
        c.execute("UPDATE sessions SET n_events=? WHERE id=?", (int(14 * 60 * 510), sid))

    Settings(dpi=DPI).save(paths.settings)
    print(f"seeded {len(plan)} matches into {paths.db}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True, help="throwaway data folder (will be overwritten)")
    seed(Path(ap.parse_args().home))
