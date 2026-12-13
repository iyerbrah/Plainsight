"""The SQLite store: runs, the cache lookup, ops totals and sources."""
import time

from store import Store


def run(i, **extra):
    base = {"id": f"r{i}", "created": time.time(), "source_id": "olist", "question": f"q{i}", "model": "m",
            "status": "answered", "steps": 2, "input_tokens": 100, "output_tokens": 10, "cost_usd": 0.001,
            "latency_ms": 100 * i, "claims": 2, "grounded": 1, "events": [{"type": "start"}]}
    return base | extra


def test_runs_round_trip_and_cache(tmp_path):
    store = Store(tmp_path / "s.db")
    store.save_run(run(1, cache_key="olist|q1"))
    assert store.get_run("r1")["events"] == [{"type": "start"}]
    assert store.cached_run("olist|q1")["id"] == "r1"
    assert store.cached_run("olist|other") is None
    store.save_run(run(2, cache_key="olist|q2", status="error"))
    assert store.cached_run("olist|q2") is None  # failed runs are never served from the cache


def test_daily_totals(tmp_path):
    store = Store(tmp_path / "s.db")
    for i in range(1, 5):
        store.save_run(run(i))
    day = store.daily_totals()[0]
    assert day["runs"] == 4 and abs(day["cost"] - 0.004) < 1e-9
    assert day["p50_ms"] == 300 and day["p95_ms"] == 400
    assert store.spent_today() > 0.0039


def test_sources(tmp_path):
    store = Store(tmp_path / "s.db")
    store.save_source("abc", "sales.csv", {"tables": []}, expires=time.time() - 1)
    store.update_source("abc", notes="# Notes")
    assert store.get_source("abc")["notes"] == "# Notes"
    assert store.expired_sources() == ["abc"]
    store.delete_source("abc")
    assert store.get_source("abc") is None
