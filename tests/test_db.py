from aimcoach.db import Database


def test_queue_claim_complete_retry_dead(tmp_path):
    db = Database(tmp_path / "x.db")
    a = db.enqueue("k", {"n": 1})
    db.enqueue("k", {"n": 2}, delay_s=3600)
    job = db.claim()
    assert job.id == a and job.attempts == 1
    assert db.claim() is None  # second is delayed
    assert db.retry(job, "boom")  # back in the queue with backoff
    assert db.claim() is None
    job2 = db.claim(now=1e12)
    assert job2.payload == {"n": 1} or job2.payload == {"n": 2}


def test_dead_after_max_attempts(tmp_path):
    db = Database(tmp_path / "x.db")
    db.enqueue("k", {}, max_attempts=2)
    j = db.claim()
    assert db.retry(j, "1")
    j = db.claim(now=1e12)
    assert not db.retry(j, "2")
    assert db.list_jobs()[0]["status"] == "dead"


def test_rate_limit_wait_does_not_use_attempt(tmp_path):
    db = Database(tmp_path / "x.db")
    db.enqueue("k", {}, max_attempts=1)
    for _ in range(5):
        j = db.claim(now=1e12)
        assert db.retry(j, "429", delay_s=1, count_attempt=False)


def test_dedupe_and_recover(tmp_path):
    db = Database(tmp_path / "x.db")
    a = db.enqueue("k", {}, dedupe_key="x")
    assert db.enqueue("k", {}, dedupe_key="x") == a
    db.claim()
    assert db.recover_running() == 1
    j = db.claim()
    db.complete(j.id)
    assert db.enqueue("k", {"again": 1}, dedupe_key="x") == a  # re-armed
    assert db.claim().payload == {"again": 1}


def test_match_upsert_keeps_fields(tmp_path):
    db = Database(tmp_path / "x.db")
    db.upsert_match(1, start_time=10.0, status="pending")
    db.upsert_match(1, hero_id=7, start_time=None)
    m = db.get_match(1)
    assert m["start_time"] == 10.0 and m["hero_id"] == 7 and m["status"] == "pending"
    db.kv_set("a", [1, 2])
    assert db.kv_get("a") == [1, 2]
