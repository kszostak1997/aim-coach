# AimCoach

A Deadlock aim coach and sensitivity analyzer for Windows. It records your real matches
passively, fetches the replays by itself, and (from Milestone 2 on) turns repeated aim errors
into explained sensitivity or technique recommendations. It is not an aim trainer. The full
brief is in [docs/PLAN.md](docs/PLAN.md).

## Anti-cheat safety

AimCoach only listens to raw mouse input (Windows Raw Input, `RIDEV_INPUTSINK`, without
`NOLEGACY`/`CAPTUREMOUSE`), reads files and makes HTTP requests. It never opens, reads, hooks or
injects into the game process, never draws overlays and never sends input. It does not use
deadlock-api's "ingest" tool.

## Setup

```
uv sync
uv run aimcoach            # watcher + recorder + job worker + dashboard on http://127.0.0.1:8765
```

Data lives in `%LOCALAPPDATA%\AimCoach\` (on Linux `~/.local/share/aimcoach`; override with
`--home` or `AIMCOACH_HOME`).

Useful commands:

| Command | What it does |
| --- | --- |
| `aimcoach record --seconds 10` | Windows: record right now, to check Raw Input works |
| `aimcoach web` | dashboard only |
| `aimcoach import-recording FILE [--start-wall UNIX]` | make a session from a recorded mouse file (Parquet/CSV with `t_us,dx,dy`) |
| `aimcoach import-demo 123.dem [--session ID]` | queue a demo for parse and sync |
| `aimcoach work` | run queued jobs now and exit |

Tests: `uv run pytest`. Everything except `capture/*_win.py` runs on Linux; the recorded-file
backend (`aimcoach.capture.recorded`) stands in for live capture.

## Milestone 1 status

Pipeline: game starts → session recorded (mouse events with QPC µs timestamps, foreground/cursor
context at 10 Hz, wall-clock anchors every 10 s) → game exits → after `fetch_delay_s` a durable
job finds the session's matches in your match history → salts from Steam's HTTP cache or the API
→ `.dem.bz2` from Valve → boon → Parquet → sync (time offset + measured deg/count). Any step
that fails is retried with backoff (5 min … 12 h); a replay that never shows up marks the match
mouse-only. Rate limits wait without using up retries. A watcher on Deadlock's replay folder is
the fallback, and the only source when the privacy toggle is off.

### Verify early

| Item | Status |
| --- | --- |
| boon has Windows wheels | **Confirmed**: boon-deadlock 0.19.0 ships `cp312-win_amd64`. Pinned to `==0.19.0`. |
| Salts response shape / replay URL | **Not confirmed** (the API was not reachable from the build environment). The client accepts `demo_url`/`replay_url`, else builds `http://replay{cluster_id}.valve.net/1422450/{match_id}_{replay_salt}.dem.bz2`, and rejects anything else. |
| Match-history fields | **Not confirmed**. Expects `match_id`, `start_time`, optional `match_duration_s`/`duration_s`, `hero_id`. |
| API key transport | **Not confirmed**. Sent as an `X-API-Key` header. |
| Where Steam's HTTP cache stores replay URLs | **Not confirmed**. Scans `Steam/appcache/httpcache`, `Steam/config/htmlcache`, `Steam/htmlcache`, `%LOCALAPPDATA%/Steam/htmlcache` (files < 14 days, read-only). |
| Deadlock's replay folder | **Not confirmed**. Tries `<Deadlock>/game/citadel/replays` and `.../demos`; settable in Settings. |
| Demo tick rate and angle precision | Tick rate is read from each demo at runtime. Precision **not confirmed** (no real demo yet). |
| boon `steam_id` format in `player_ticks` | **Not confirmed** whether it is SteamID64 or the account id; both are matched. |
| Exe name | **Not confirmed**. Watches `deadlock.exe` and `project8.exe`; settable. |
| Deadlock yaw 0.044, FOV definition | Yaw is measured by sync on every replay (`deg_per_count` / your sens); FOV is Milestone 4. |
