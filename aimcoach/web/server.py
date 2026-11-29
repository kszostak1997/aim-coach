"""Local dashboard (localhost only). FastAPI + Jinja2 + HTMX; Plotly.js is vendored for charts."""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, fields
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Settings
from ..db import Database
from ..deadlock.parse import boon_version
from ..jobs import retry_match
from ..paths import Paths

HERE = Path(__file__).parent

STATUS_LABELS = {
    "pending": "Waiting for replay",
    "downloading": "Downloading replay",
    "downloaded": "Parsing",
    "parsed": "Syncing",
    "synced": "Ready",
    "mouse_only": "Mouse-only",
    "error": "Error",
}


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return ""
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _fmt_dur(s: float | None) -> str:
    if not s:
        return ""
    return f"{int(s) // 60}:{int(s) % 60:02d}"


def create_app(paths: Paths | None = None) -> FastAPI:
    paths = (paths or Paths.default()).ensure()
    db = Database(paths.db)
    app = FastAPI(title="AimCoach", docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["time"] = _fmt_time
    templates.env.filters["dur"] = _fmt_dur
    templates.env.globals["status_label"] = lambda s: STATUS_LABELS.get(s, s)
    app.state.db = db
    app.state.paths = paths

    def settings() -> Settings:
        return Settings.load(paths.settings)

    def render(request: Request, name: str, **ctx):
        return templates.TemplateResponse(request, name, {"page": name.split(".")[0], **ctx})

    @app.get("/")
    def index():
        return RedirectResponse("/matches", status_code=307)

    def _rows():
        matches = [dict(r) for r in db.list_matches()]
        with_match = {m["session_id"] for m in matches if m["session_id"]}
        sessions = [dict(s) for s in db.list_sessions() if s["id"] not in with_match]
        return matches, sessions

    @app.get("/matches", response_class=HTMLResponse)
    def matches(request: Request):
        m, s = _rows()
        return render(request, "matches.html", matches=m, sessions=s)

    @app.get("/matches/rows", response_class=HTMLResponse)
    def match_rows(request: Request):
        m, s = _rows()
        return render(request, "_match_rows.html", matches=m, sessions=s)

    @app.post("/matches/{match_id}/retry", response_class=HTMLResponse)
    def retry(request: Request, match_id: int):
        retry_match(db, match_id)
        m, s = _rows()
        return render(request, "_match_rows.html", matches=m, sessions=s)

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs(request: Request):
        return render(request, "jobs.html", jobs=[dict(j) for j in db.list_jobs(100)])

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, saved: bool = False):
        return render(request, "settings.html", s=settings(), saved=saved,
                      boon=boon_version(), home=str(paths.home))

    @app.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        cur = asdict(settings())
        for f in fields(Settings):
            if f.type in ("bool", bool):
                cur[f.name] = form.get(f.name) == "on"
            elif f.name in form:
                raw = str(form[f.name]).strip()
                if f.name == "game_exes":
                    cur[f.name] = [x.strip() for x in raw.split(",") if x.strip()]
                elif f.type in ("int", int):
                    cur[f.name] = int(float(raw or 0))
                elif f.type in ("float", float):
                    cur[f.name] = float(raw or 0)
                else:
                    cur[f.name] = raw
        Settings(**cur).save(paths.settings)
        return RedirectResponse("/settings?saved=1", status_code=303)

    @app.get("/coming/{name}", response_class=HTMLResponse)
    def coming(request: Request, name: str):
        return render(request, "coming.html", name=name)

    return app
