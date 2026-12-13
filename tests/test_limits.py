"""The limits: runs per visitor per rolling hour, and a daily dollar cap for the whole site."""
import pytest

from limits import Limiter
from store import Store


class Clock:
    def __init__(self, now=1_800_000_000):  # a fixed moment, mid-day UTC
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "s.db")


def spend(store, clock, usd):
    store.save_run({"id": f"r{clock.now}{usd}", "created": clock.now, "source_id": "olist", "question": "q",
                    "model": "m", "status": "answered", "cost_usd": usd, "events": []})


def test_hourly_limit_is_per_visitor(store):
    lim = Limiter(store, per_hour=2, daily_usd=5, clock=Clock())
    assert lim.take("a") is None
    assert lim.take("a") is None
    assert lim.take("a") == "hour"
    assert lim.take("b") is None  # someone else is not affected
    assert lim.left("a") == 0 and lim.left("b") == 1


def test_hour_rolls_over(store):
    clock = Clock()
    lim = Limiter(store, per_hour=1, daily_usd=5, clock=clock)
    assert lim.take("a") is None
    clock.now += 3599
    assert lim.take("a") == "hour"
    clock.now += 2
    assert lim.take("a") is None


def test_daily_spend_cap_covers_everyone_and_resets_next_day(store):
    clock = Clock()
    lim = Limiter(store, per_hour=100, daily_usd=1.0, clock=clock)
    assert lim.take("a") is None
    spend(store, clock, 1.0)
    assert lim.take("b") == "day" and lim.left("c") == 0
    clock.now += 86400
    assert lim.take("b") is None


def test_limits_are_shared_between_processes(tmp_path):
    """Two Store objects on one file stand in for two uvicorn workers."""
    clock = Clock()
    one = Limiter(Store(tmp_path / "s.db"), per_hour=1, daily_usd=5, clock=clock)
    two = Limiter(Store(tmp_path / "s.db"), per_hour=1, daily_usd=5, clock=clock)
    assert one.take("a") is None
    assert two.take("a") == "hour"
