"""Real-data check from the plan: one real Deadlock demo through parse -> sync.

Skipped unless both are given:
    AIMCOACH_TEST_DEMO=path/to/<match_id>.dem
    AIMCOACH_TEST_SESSION=path/to/a/recorded/session/dir
    AIMCOACH_TEST_ACCOUNT=<your SteamID3>
"""

import os
from pathlib import Path

import pytest

from aimcoach.deadlock.parse import my_ticks, parse_demo
from aimcoach.jobs import Pipeline

DEMO = os.environ.get("AIMCOACH_TEST_DEMO")
SESSION = os.environ.get("AIMCOACH_TEST_SESSION")
ACCOUNT = os.environ.get("AIMCOACH_TEST_ACCOUNT")


@pytest.mark.skipif(not (DEMO and SESSION and ACCOUNT), reason="no real demo/session given")
def test_real_demo_sync(tmp_path):
    parsed = parse_demo(Path(DEMO), tmp_path / "parsed")
    print("tick_rate", parsed.tick_rate, "match", parsed.meta.get("match_id"))
    mine = my_ticks(parsed, int(ACCOUNT))
    assert mine.height > 1000, "own player not found: check steam_id format in player_ticks"
    res = Pipeline._sync_one(Path(SESSION), mine, parsed.tick_rate, None)
    print(res)
    assert res.peak > 0.9
