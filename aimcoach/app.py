"""AimCoach entry point.

``aimcoach run`` (default) starts everything: game process watcher -> recorder, the durable job
worker, the replay-folder watcher and the localhost dashboard. Tray icon and toasts arrive in
Milestone 3.

Development commands (work on Linux):
    aimcoach web                         dashboard only
    aimcoach import-recording FILE       turn a recorded mouse file into a session
    aimcoach import-demo FILE.dem        queue a demo for parse + sync
    aimcoach work                        run queued jobs now, then exit
    aimcoach record --seconds 10         (Windows) record right now to check Raw Input
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
import threading
import time
from pathlib import Path

from .capture.base import (
    ContextBackend,
    MouseBackend,
    default_context_backend,
    default_mouse_backend,
)
from .capture.process_watch import ProcessWatcher
from .capture.recorder import Recorder
from .config import Settings
from .db import Database
from .deadlock.fetch import ReplayFolderWatcher
from .jobs import Pipeline, Worker
from .paths import Paths

log = logging.getLogger("aimcoach")


def new_session_id() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


class SessionManager:
    """Glue between the process watcher and the recorder."""

    def __init__(self, paths: Paths, db: Database, settings, *,
                 mouse_factory=default_mouse_backend,
                 context_factory=default_context_backend):
        self.paths, self.db, self.settings = paths, db, settings
        self.mouse_factory = mouse_factory
        self.context_factory = context_factory
        self.recorder: Recorder | None = None
        self.session_id: str | None = None
        self._lock = threading.Lock()

    def on_start(self, exe: str) -> None:
        with self._lock:
            if self.recorder:
                return
            sid = new_session_id()
            d = self.paths.session_dir(sid)
            mouse: MouseBackend = self.mouse_factory()
            ctx: ContextBackend = self.context_factory(exe)
            rec = Recorder(d, mouse, ctx, exe=exe)
            rec.start()
            self.db.add_session(sid, rec.started_wall or time.time(), str(d), exe,
                                getattr(mouse, "name", "?"))
            self.recorder, self.session_id = rec, sid
            log.info("recording session %s", sid)

    def on_stop(self, exe: str) -> None:
        with self._lock:
            rec, sid = self.recorder, self.session_id
            self.recorder = self.session_id = None
        if not rec or not sid:
            return
        stats = rec.stop()
        self.db.finish_session(sid, rec.ended_wall or time.time(), stats.n_events)
        self.db.enqueue("fetch_session", {"session_id": sid},
                        delay_s=self.settings().fetch_delay_s, dedupe_key=f"fetch_session:{sid}")
        log.info("session %s finished: %d events, %d dropped", sid, stats.n_events,
                 stats.dropped)


def _settings_loader(paths: Paths):
    return lambda: Settings.load(paths.settings)


def cmd_run(paths: Paths, args) -> None:
    import uvicorn

    from .web.server import create_app

    db = Database(paths.db)
    settings = _settings_loader(paths)
    s = settings()
    pipeline = Pipeline(db, paths, settings)
    worker = Worker(pipeline)
    worker.start()
    mgr = SessionManager(paths, db, settings)
    watcher = ProcessWatcher(s.game_exes, mgr.on_start, mgr.on_stop)
    watcher.start()

    def on_new_replay(mid: int, path: Path) -> None:
        if not db.get_match(mid) or db.get_match(mid)["status"] in ("pending", "mouse_only"):
            db.enqueue("import_local", {"match_id": mid, "path": str(path)},
                       dedupe_key=f"import:{mid}")

    replays = ReplayFolderWatcher(pipeline.replay_folders, on_new_replay)
    replays.poll()  # remember what is already there without importing the whole backlog
    replays.start()
    try:
        uvicorn.run(create_app(paths), host="127.0.0.1", port=args.port or s.web_port,
                    log_level="warning")
    finally:
        watcher.stop()
        replays.stop()
        worker.stop()


def cmd_web(paths: Paths, args) -> None:
    import uvicorn

    from .web.server import create_app

    uvicorn.run(create_app(paths), host="127.0.0.1",
                port=args.port or Settings.load(paths.settings).web_port)


def cmd_import_recording(paths: Paths, args) -> None:
    from .capture.recorded import read_events
    from .capture.recorder import write_session

    db = Database(paths.db)
    sid = new_session_id()
    df = read_events(Path(args.file))
    start_wall = args.start_wall if args.start_wall is not None else time.time()
    meta = write_session(paths.session_dir(sid), df, start_wall, exe="deadlock.exe")
    db.add_session(sid, meta["started_at"], str(paths.session_dir(sid)), "deadlock.exe",
                   "recorded")
    db.finish_session(sid, meta["ended_at"], meta["n_events"])
    if not args.no_fetch:
        db.enqueue("fetch_session", {"session_id": sid}, dedupe_key=f"fetch_session:{sid}")
    print(f"session {sid}: {meta['n_events']} events")


def cmd_record(paths: Paths, args) -> None:
    """Record for N seconds right now (Windows check that Raw Input works)."""
    db = Database(paths.db)
    mgr = SessionManager(paths, db, _settings_loader(paths))
    mgr.on_start("manual")
    sid = mgr.session_id
    print(f"recording {args.seconds}s into session {sid}; move the mouse...")
    time.sleep(args.seconds)
    mgr.on_stop("manual")
    from .capture.recorder import load_session

    s = load_session(paths.session_dir(sid))
    print(f"{s.mouse.height} events, devices {s.meta.get('devices')}, "
          f"primary device {s.primary_device()}, dropped {s.meta.get('dropped')}")


def cmd_import_demo(paths: Paths, args) -> None:
    import re

    db = Database(paths.db)
    src = Path(args.file)
    m = re.match(r"(\d+)", src.name)
    if not m:
        sys.exit("demo file name must start with the match id, e.g. 12345678.dem")
    mid = int(m.group(1))
    db.upsert_match(mid, session_id=args.session, source="manual", status="pending")
    db.enqueue("import_local", {"match_id": mid, "path": str(src)}, dedupe_key=f"import:{mid}")
    print(f"queued match {mid}; run `aimcoach work` to process now")


def cmd_work(paths: Paths, args) -> None:
    db = Database(paths.db)
    db.recover_running()
    n = Pipeline(db, paths, _settings_loader(paths)).run_pending()
    print(f"ran {n} job(s)")
    for j in db.list_jobs(10):
        print(f"  {j['kind']:<16} {j['status']:<7} {(j['last_error'] or '')[:100]}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="aimcoach")
    p.add_argument("--home", help="data folder (default %%LOCALAPPDATA%%\\AimCoach)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--port", type=int)
    w = sub.add_parser("web")
    w.add_argument("--port", type=int)
    ir = sub.add_parser("import-recording")
    ir.add_argument("file")
    ir.add_argument("--start-wall", type=float, help="unix time of the file's first event")
    ir.add_argument("--no-fetch", action="store_true")
    idm = sub.add_parser("import-demo")
    idm.add_argument("file")
    idm.add_argument("--session")
    sub.add_parser("work")
    rc = sub.add_parser("record")
    rc.add_argument("--seconds", type=float, default=10)
    p.set_defaults(port=None)
    args = p.parse_args(argv)
    paths = (Paths(Path(args.home)) if args.home else Paths.default()).ensure()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(paths.logs / "aimcoach.log")],
    )
    {"run": cmd_run, None: cmd_run, "web": cmd_web, "import-recording": cmd_import_recording,
     "import-demo": cmd_import_demo, "work": cmd_work, "record": cmd_record}[args.cmd](paths, args)


if __name__ == "__main__":
    main()
