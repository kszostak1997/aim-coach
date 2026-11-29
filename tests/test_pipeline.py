"""fetch -> download -> parse -> sync, end to end with a mocked API/Valve and a fake boon."""

import httpx
import pytest
from fastapi.testclient import TestClient

from aimcoach.capture.recorder import write_session
from aimcoach.config import Settings
from aimcoach.db import Database
from aimcoach.jobs import Pipeline, retry_match
from aimcoach.web.server import create_app

from .fakes import ACCOUNT, FakeDemo, demo_ticks_for, fake_demo_bz2, mouse_events

W = 1_700_000_000.0
DPC = 0.044 * 0.8


def _setup(paths, *, share=True, salts_status=200, demo_fail=False, key=""):
    Settings(steam_account_id=ACCOUNT, share_steam_id=share,
             deadlock_api_key=key).save(paths.settings)
    db = Database(paths.db)
    mouse = mouse_events(300)
    write_session(paths.session_dir("s1"), mouse, W)
    db.add_session("s1", W, str(paths.session_dir("s1")), "deadlock.exe", "recorded")
    db.finish_session("s1", W + 300, mouse.height)
    t0 = W + 20.0  # demo tick 0 is 20 s into the recording
    ticks = demo_ticks_for(mouse, W, t0, DPC, start_s=10, dur_s=240)
    requests = []

    def handler(req: httpx.Request):
        requests.append(str(req.url))
        u = req.url
        if u.path == f"/v1/players/{ACCOUNT}/match-history":
            return httpx.Response(200, json=[
                {"match_id": 555, "start_time": int(t0), "match_duration_s": 250, "hero_id": 7},
                {"match_id": 111, "start_time": int(W - 86400), "match_duration_s": 1800},
            ])
        if u.path == "/v1/matches/555/salts":
            if salts_status != 200:
                return httpx.Response(salts_status)
            return httpx.Response(200, json={"match_id": 555, "cluster_id": 77,
                                             "replay_salt": 4242, "metadata_salt": 1})
        if u.host == "replay77.valve.net" and u.path == "/1422450/555_4242.dem.bz2":
            return httpx.Response(200, content=fake_demo_bz2())
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    pipe = Pipeline(db, paths, lambda: Settings.load(paths.settings), http=http,
                    demo_factory=lambda p: FakeDemo(ticks, fail=demo_fail))
    pipe.settings().save(paths.settings)
    db.enqueue("fetch_session", {"session_id": "s1"})
    return db, pipe, requests, t0


def test_full_pipeline(paths):
    db, pipe, _reqs, t0 = _setup(paths)
    pipe.run_pending()
    m = db.get_match(555)
    assert m["status"] == "synced", m["error"]
    assert m["sync_peak"] > 0.9
    assert m["sync_offset_s"] == pytest.approx(t0, abs=1 / 64)
    assert m["deg_per_count"] == pytest.approx(DPC, rel=0.01)
    assert m["est_sensitivity"] == pytest.approx(0.8, rel=0.01)
    assert db.get_match(111) is None  # outside the session
    assert (paths.match_dir(555) / "player_ticks.parquet").exists()

    client = TestClient(create_app(paths))
    page = client.get("/matches")
    assert page.status_code == 200 and "555" in page.text and "Ready" in page.text
    assert client.get("/static/vendor/htmx.min.js").status_code == 200
    assert client.get("/static/vendor/plotly.min.js").status_code == 200
    assert client.get("/jobs").status_code == 200


def test_missing_replay_becomes_mouse_only(paths):
    # With a key the salt budget is not what limits this test.
    db, pipe, _reqs, _ = _setup(paths, salts_status=404, key="k")
    for _ in range(10):  # step through the backoff schedule
        pipe.run_pending(max_jobs=5, now=1e12)
    m = db.get_match(555)
    assert m["status"] == "mouse_only"
    assert "replay unavailable" in m["error"]


def test_salt_rate_limit_waits_without_burning_attempts(paths):
    db, pipe, reqs, _ = _setup(paths, salts_status=502)
    pipe.run_pending()
    salt_calls = [r for r in reqs if "salts" in r]
    assert len(salt_calls) == 1  # 502 -> backoff; nothing else hits the API now
    for _ in range(5):
        pipe.run_pending(max_jobs=1, now=1e12)
    assert len([r for r in reqs if "salts" in r]) == 3  # no-key budget: 3 per hour
    job = next(j for j in db.list_jobs() if j["kind"] == "download_replay")
    assert job["status"] == "queued" and "rate limited" in job["last_error"]


def test_privacy_off_makes_no_requests(paths):
    db, pipe, reqs, _ = _setup(paths, share=False)
    pipe.run_pending()
    assert reqs == []
    assert db.get_session("s1")["status"] == "done"


def test_boon_failure_shows_update_hint_and_retry(paths):
    db, pipe, _, _ = _setup(paths, demo_fail=True)
    pipe.run_pending()
    m = db.get_match(555)
    assert m["status"] == "error" and "upgrade-package boon-deadlock" in m["error"]
    pipe.demo_factory = None
    retry_match(db, 555)
    assert db.get_match(555)["status"] == "pending"


def test_settings_roundtrip(paths):
    client = TestClient(create_app(paths))
    r = client.post("/settings", data={"dpi": "1600", "deadlock_sensitivity": "0.6",
                                       "game_exes": "deadlock.exe, x.exe"},
                    follow_redirects=False)
    assert r.status_code == 303
    s = Settings.load(paths.settings)
    assert s.dpi == 1600 and s.deadlock_sensitivity == 0.6 and s.game_exes == ["deadlock.exe",
                                                                              "x.exe"]
    assert s.share_steam_id is False  # unchecked box
    assert "1600" in client.get("/settings").text
