# AimCoach plan

Build "AimCoach": a Deadlock aim coach and sensitivity analyzer for Windows. It is NOT an aim trainer.
Step 1: save this brief as docs/PLAN.md, run `git init`, and commit. Then start Milestone 1.

## Goal
Record my real Deadlock matches and collect aim statistics. Find repeated errors (overshoot,
undershoot, slow settling, jitter, etc.) and turn them into explained sensitivity or technique
recommendations. Deadlock is the main focus.
Secondary feature (last milestone): an open-ended sensitivity unifier. It keeps one "master
feel" (DPI + target cm/360) and lets me add any new game so it feels the same as Deadlock.

## Decisions already made
- I game on Windows. It will be developed on Linux too, so everything except capture/*_win.py
  must run cross-platform. Add a "recorded file" capture backend so analysis can be tested
  without Windows.
- Interface: a local web dashboard (localhost) plus a background recorder that starts by itself
  when Deadlock launches.
- Replays: fetch them automatically with no input from me. A folder watcher is the fallback.
- Unifier: open-ended local game registry plus a calibration wizard. mouse-sensitivity.com has
  no public API, so don't scrape it.

## Hard rule: anti-cheat safety (Deadlock uses VAC)
Never read game memory, never inject into or hook the game process, never draw overlays,
never send synthetic input. Only:
- listen passively through Windows Raw Input,
- read files,
- make HTTP calls.
Do NOT use deadlock-api's "ingest" tool: it reads game memory and uses saved Steam tokens.

## Stack
- Python 3.12 managed with uv.
- numpy, scipy, polars.
- boon-deadlock >= 0.11 for demo parsing (`from boon import Demo`). Its datasets are Polars
  DataFrames:
  - player_ticks has x, y, z, pitch, yaw, steam_id, hero_id, health, is_alive, ammo_fraction.
  - damage has tick, attacker/victim hero ids, hitgroup_id (1 = head), ability_id.
  - players has team_num and steam_id.
- FastAPI + Jinja2 + HTMX + Plotly.js (bundled locally, no Node build).
- SQLite, psutil, httpx, pystray.
- Data goes in %LOCALAPPDATA%\AimCoach\.

## Architecture (package aimcoach/)
- capture/
  - raw_input_win.py: message-only window, RegisterRawInputDevices for the mouse with
    RIDEV_INPUTSINK, QPC µs timestamps, dx/dy/buttons/wheel, active device chosen
    automatically.
  - context_win.py: 10 Hz poll of the foreground process and whether the cursor is
    hidden/clipped (hidden = in a match, not a menu).
  - recorder.py: ring buffer, writer thread, Parquet output, wall-clock anchors every 10 s.
  - process_watch.py: starts and stops sessions when deadlock.exe (or project8.exe) runs.
- deadlock/
  - steam.py: read loginusers.vdf, convert SteamID64 to SteamID3.
  - fetch.py: replay fetch (flow below).
  - parse.py: boon output to Parquet.
  - sync.py: align the mouse recording with the demo.
  - geometry.py: camera origin and aim point.
  - engagements.py: per-fight analysis.
- analysis/
  - motion.py: counts to degrees and cm, Savitzky-Golay velocity, split motion into
    submovements.
  - flicks.py: classify overshoot/undershoot/clean; settle time; click timing; premature
    shots.
  - stability.py: hold-aim jitter RMS in degrees, power in the 6–12 Hz tremor band.
  - ergonomics.py: lift/reset rate, physical travel vs pad size, path curvature, drift angle,
    left/right asymmetry, warm-up and fatigue curve.
- coach/
  - stats.py: Theil–Sen slopes, bootstrap confidence intervals.
  - recommend.py: rules produce recommendations, each with evidence.
  - history.py: before/after (A/B) evaluation of accepted changes.
- unify/ (Milestone 4): registry, conversion, calibration.
- web/ pages: Matches, Match report, Trends, Coach, Settings; later Unifier and Calibration.
- app.py: watcher + recorder + durable SQLite job queue + web server + tray icon + toast
  "Match analyzed".

## Deadlock analysis
1. Sync:
   - Cross-correlate mouse yaw rate (counts × deg/count) with my demo yaw rate. This gives the
     time offset and splits a recorded session into its matches.
   - Regress demo Δyaw on mouse counts to get the effective deg/count. That reveals my real
     sensitivity automatically and verifies the community yaw value of 0.044.
2. Geometry:
   - Deadlock is third-person, so the camera ray starts at pawn position + shoulder/back/up
     offset.
   - Aim point = enemy position + per-hero head height.
   - Calibrate both offsets from my head hits: at damage ticks with hitgroup_id == 1 from
     hitscan weapons, the crosshair must have been on the head.
3. Engagements:
   - Flick gain against the real target: g = 1 − (e1·ê0)/|e0|, where e0 is the angular error
     at flick onset and e1 the error after the primary submovement. g > 1 is overshoot.
     Split by horizontal/vertical, direction, amplitude, distance and target speed.
   - Tracking while firing: gain (regression of my view's angular velocity on the target's)
     and lag (cross-correlation), plus RMS error.
   - Crosshair placement: offset to the head when the engagement starts.
   - Headshot % by hero and range; approximate accuracy from ammo_fraction drops vs hits.
   - Projectile heroes: lead-adjust when bullet speed is known, otherwise exclude tracking and
     flag it in the report.
4. Mouse-only analysis is always computed and works without a replay.

## Recommendation rules
- Fit A_prim ≈ g·A_req + b robustly. If the 95% CI of g is outside [0.97, 1.03], with at
  least 40 flicks over at least 2 matches, propose Δsens = clamp(−0.5·ln g, ±8%).
- Fit mouse-only and replay-based g separately; never pool them.
  - Mouse-only: A_req is inferred as A_prim + signed corrections. Require a larger sample and
    report lower confidence.
  - If the two disagree, the replay estimate wins and the report shows both.
- b ≠ 0 with g ≈ 1: crosshair-placement tip, not a sensitivity change.
- Range effect (overshoot small flicks, undershoot big ones) is normal human behavior:
  technique tip only.
- Tracking gain < 0.9 with low lag: small sensitivity increase. High lag: predictive-tracking
  tip.
- Hold jitter > ~25% of head angular size plus many corrections: about −5%.
- High reset rate or p95 travel > 80% of half the pad width: raise sensitivity or use more arm.
- When rules conflict, show the trade-off.
- Technique tips also come from vertical bias, asymmetry, drift angle, premature shots,
  settling, warm-up and fatigue.
- Guardrails: one pending change at a time; A/B over the next N matches, then confirm or
  revert; every recommendation shows its evidence chart and confidence.
- Accepting a change updates the master cm/360.

## Replay auto-fetch flow
1. Session ends.
2. Read SteamID3 from Steam's config/loginusers.vdf.
3. GET https://api.deadlock-api.com/v1/players/{id}/match-history and find the matches that
   overlap the recorded session.
4. Look for salts locally first: scan Steam's HTTP cache for .../1422450/{match}_{salt}...
   URLs.
5. Otherwise GET /v1/matches/{id}/salts.
6. Download the .dem.bz2 from Valve's replay server, decompress, parse, sync, analyze, toast.
7. Fallback: watch Deadlock's replay download folder.

Known issues to handle:
- Privacy: SteamID3 goes to deadlock-api.com. Add a settings toggle to turn it off.
- Unofficial API: one client module with response validation; fall back gracefully.
- Rate limits without a key: ~3 salt fetches/h, 1 forced history refresh/h. Queue the backlog
  and support an optional API key.
- Coverage gaps: retry with backoff; 404 and 502 do happen. After repeated failures, mark the
  match mouse-only.
- Replays are not available right away and expire after some time: fetch a few minutes after
  the session.
- boon can break after Deadlock patches: pin its version and show a clear error with an
  update hint.
- Disk: keep the parsed Parquet and delete the .dem after 7 days.

## Unifier (Milestone 4)
- cm/360 = 360 / (yaw·sens·DPI) · 2.54
- sens_B = sens_A · yaw_A/yaw_B · ratio
  - ratio = 1 for 360° distance (the default)
  - Monitor distance match: ratio = atan(c·tan(hB/2)) / atan(c·tan(hA/2))
  - Focal length (MDM 0%): ratio = tan(hB/2) / tan(hA/2)
  - Convert FOV to horizontal FOV at my aspect ratio first.
- Registry: one JSON profile per game (exe, yaw, sensitivity formula, FOV + type, ADS
  multipliers, verified flag), with import/export. Seed it with deadlock.json only.
- Passive yaw calibration: set a known sensitivity, press a RegisterHotKey hotkey, turn N full
  rotations, press it again. yaw = 360·N / (counts·sens). Run 3 times and report the spread.
- DPI ruler check (move 10 cm).
- Toast on game launch with the sensitivity to set.

## Milestones
1. Scaffold, recorder, process watcher, Steam account read, auto-fetch with fallbacks, boon
   parse, sync, SQLite + job queue, dashboard shell with a Matches list.
2. Geometry calibration, engagement analysis, motor analysis, Match report page with charts.
3. Recommendation engine, Coach and Trends pages, accept/revert with A/B, tray icon,
   autostart, toasts.
4. Unifier, calibration wizard, DPI check.

## Verify early (don't trust these yet)
- The exact salts response shape and replay URL (demo_url field, or
  replay{cluster}.valve.net/1422450/{match}_{salt}.dem.bz2).
- Where Steam's HTTP cache stores replay URLs.
- Deadlock's replay folder.
- Demo tick_rate and angle precision.
- That boon has Windows wheels.
- The exe name.
- Deadlock yaw 0.044 and how its FOV is defined.

## Tests
- Synthetic minimum-jerk flicks with injected g = 1.12: the detector recovers g within ±0.03,
  and the recommender proposes about −5.5%. With g = 1.0 it proposes nothing.
- Synthetic tracking with a known gain and lag is recovered.
- Unit test: at 800 DPI, CS2 1.5 (yaw 0.022) = Deadlock 0.75 (yaw 0.044) = 34.64 cm/360.
- One real Deadlock demo through fetch → parse → sync: correlation peak > 0.9, and head-hit
  error < ~1° after calibration.
- Manual on Windows: play a match → it is recorded and fetched automatically → toast → the
  report shows stats and a recommendation (or "not enough data yet").
