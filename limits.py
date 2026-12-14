"""Limits for the public site, so nobody can run up the model bill.

- each visitor address can start RATE_LIMIT_PER_HOUR runs in any rolling hour;
- the whole site stops starting runs once today's spend (UTC day, from the stored traces) reaches
  DAILY_SPEND_CAP_USD.

Both are counted in the shared SQLite store, so they hold across workers and restarts.
"""
import os
import time

from dotenv import load_dotenv

from store import Store

load_dotenv()

PER_HOUR = int(os.environ.get("RATE_LIMIT_PER_HOUR", "10"))
DAILY_SPEND_CAP_USD = float(os.environ.get("DAILY_SPEND_CAP_USD", "0.5"))
HOUR = 3600


class Limiter:
    def __init__(self, store: Store, per_hour=PER_HOUR, daily_usd=DAILY_SPEND_CAP_USD, clock=time.time):
        self.store = store
        self.per_hour = per_hour
        self.daily_usd = daily_usd
        self.clock = clock

    def take(self, visitor):
        """Use up one run. Returns None if allowed, else "hour" or "day" for the limit that was hit."""
        now = self.clock()
        if self.store.spent_today(now) >= self.daily_usd:
            return "day"
        if self.store.hits_since(visitor, now - HOUR) >= self.per_hour:
            return "hour"
        self.store.add_hit(visitor, now)
        return None

    def left(self, visitor):
        """Runs this visitor can still start this hour (0 if the site is at its daily cap)."""
        now = self.clock()
        if self.store.spent_today(now) >= self.daily_usd:
            return 0
        return max(0, self.per_hour - self.store.hits_since(visitor, now - HOUR))
