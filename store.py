"""Everything the site keeps between requests, in one SQLite file shared by every worker.

  runs     one row per agent run: the question, the full step-by-step trace, tokens, cost, latency
  sources  one row per uploaded dataset: its folder, notes (the semantic layer) and cleaning fixes
  hits     one row per run started, for the per-visitor hourly limit

The file lives in the service's state folder: systemd sets STATE_DIRECTORY (/var/lib/plainsight);
locally it is ./state. WAL mode lets several uvicorn processes read and write it at once.
"""
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  created REAL NOT NULL,
  source_id TEXT NOT NULL,
  parent_id TEXT,
  question TEXT NOT NULL,
  cache_key TEXT,
  hidden INTEGER NOT NULL DEFAULT 0,
  model TEXT NOT NULL,
  status TEXT NOT NULL,
  steps INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  latency_ms INTEGER NOT NULL DEFAULT 0,
  grounded INTEGER,
  claims INTEGER,
  events TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_created ON runs(created);
CREATE INDEX IF NOT EXISTS runs_cache ON runs(cache_key);
CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  created REAL NOT NULL,
  expires REAL,
  name TEXT NOT NULL,
  meta TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS hits (
  visitor TEXT NOT NULL,
  at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS hits_visitor ON hits(visitor, at);
CREATE TABLE IF NOT EXISTS first_looks (
  source_id TEXT PRIMARY KEY,
  created REAL NOT NULL,
  insights TEXT,
  draft_notes TEXT
);
"""


def state_dir() -> Path:
    path = Path(os.environ.get("PLAINSIGHT_STATE_DIR") or os.environ.get("STATE_DIRECTORY") or "state")
    path.mkdir(parents=True, exist_ok=True)
    return path


class Store:
    def __init__(self, path: str | Path | None = None):
        self.path = str(path or state_dir() / "plainsight.db")
        self._local = threading.local()
        self._con().executescript(SCHEMA)

    def _con(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(self.path, timeout=10, isolation_level=None, check_same_thread=False)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA busy_timeout=10000")
            self._local.con = con
        return con

    @contextmanager
    def db(self):
        con = self._con()
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise

    # ---------------------------------------------------------------- runs
    def save_run(self, run: dict):
        cols = ["id", "created", "source_id", "parent_id", "question", "cache_key", "hidden", "model", "status", "steps",
                "input_tokens", "cached_tokens", "output_tokens", "cost_usd", "latency_ms", "grounded", "claims"]
        values = [run.get(c) for c in cols] + [json.dumps(run["events"], default=str)]
        with self.db() as con:
            con.execute(
                f"INSERT OR REPLACE INTO runs ({', '.join(cols)}, events) VALUES ({', '.join('?' * (len(cols) + 1))})",
                values,
            )

    def get_run(self, run_id: str) -> dict | None:
        row = self._con().execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _run(row) if row else None

    def cached_run(self, cache_key: str, max_age_s: float = 7 * 86400) -> dict | None:
        """The newest finished run for the same question on the same data, if recent."""
        row = self._con().execute(
            "SELECT * FROM runs WHERE cache_key = ? AND status IN ('answered', 'clarify') AND created > ? "
            "ORDER BY created DESC LIMIT 1",
            (cache_key, time.time() - max_age_s),
        ).fetchone()
        return _run(row) if row else None

    def recent_runs(self, limit: int = 100) -> list[dict]:
        rows = self._con().execute(
            "SELECT * FROM runs ORDER BY created DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_run(r, events=False) for r in rows]

    def daily_totals(self, days: int = 14) -> list[dict]:
        rows = self._con().execute(
            """SELECT date(created, 'unixepoch') AS day, count(*) AS runs, sum(cost_usd) AS cost,
                      sum(status = 'error') AS errors, sum(input_tokens) AS input_tokens,
                      sum(output_tokens) AS output_tokens, sum(claims) AS claims, sum(grounded) AS grounded
               FROM runs GROUP BY 1 ORDER BY 1 DESC LIMIT ?""",
            (days,),
        ).fetchall()
        out = []
        for r in rows:
            day = dict(r)
            latencies = [x[0] for x in self._con().execute(
                "SELECT latency_ms FROM runs WHERE date(created, 'unixepoch') = ? ORDER BY latency_ms", (r["day"],))]
            day["p50_ms"] = _pct(latencies, 0.5)
            day["p95_ms"] = _pct(latencies, 0.95)
            out.append(day)
        return out

    def spent_today(self, now: float | None = None) -> float:
        day = time.strftime("%Y-%m-%d", time.gmtime(now or time.time()))
        row = self._con().execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM runs WHERE date(created, 'unixepoch') = ?", (day,)
        ).fetchone()
        return float(row[0])

    # ------------------------------------------------------------- sources
    def save_source(self, source_id: str, name: str, meta: dict, notes: str = "", expires: float | None = None):
        with self.db() as con:
            con.execute(
                "INSERT OR REPLACE INTO sources (id, created, expires, name, meta, notes) VALUES (?, ?, ?, ?, ?, ?)",
                (source_id, time.time(), expires, name, json.dumps(meta, default=str), notes),
            )

    def get_source(self, source_id: str) -> dict | None:
        row = self._con().execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        if not row:
            return None
        return dict(row) | {"meta": json.loads(row["meta"])}

    def update_source(self, source_id: str, *, meta: dict | None = None, notes: str | None = None):
        with self.db() as con:
            if meta is not None:
                con.execute("UPDATE sources SET meta = ? WHERE id = ?", (json.dumps(meta, default=str), source_id))
            if notes is not None:
                con.execute("UPDATE sources SET notes = ? WHERE id = ?", (notes, source_id))

    def expired_sources(self, now: float | None = None) -> list[str]:
        rows = self._con().execute(
            "SELECT id FROM sources WHERE expires IS NOT NULL AND expires < ?", (now or time.time(),)
        ).fetchall()
        return [r[0] for r in rows]

    def delete_source(self, source_id: str):
        with self.db() as con:
            con.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            con.execute("DELETE FROM first_looks WHERE source_id = ?", (source_id,))

    # ---------------------------------------------------------- first looks
    def save_first_look(self, source_id: str, insights: list):
        with self.db() as con:
            con.execute("INSERT INTO first_looks (source_id, created, insights) VALUES (?, ?, ?) "
                        "ON CONFLICT(source_id) DO UPDATE SET insights = excluded.insights, created = excluded.created",
                        (source_id, time.time(), json.dumps(insights, default=str)))

    def save_draft_notes(self, source_id: str, notes: str):
        with self.db() as con:
            con.execute("INSERT INTO first_looks (source_id, created, draft_notes) VALUES (?, ?, ?) "
                        "ON CONFLICT(source_id) DO UPDATE SET draft_notes = excluded.draft_notes",
                        (source_id, time.time(), notes))

    def get_first_look(self, source_id: str) -> dict | None:
        row = self._con().execute("SELECT * FROM first_looks WHERE source_id = ?", (source_id,)).fetchone()
        if not row:
            return None
        return {"insights": json.loads(row["insights"]) if row["insights"] else None, "draft_notes": row["draft_notes"],
                "created": row["created"]}

    # ---------------------------------------------------------------- hits
    def add_hit(self, visitor: str, at: float):
        with self.db() as con:
            con.execute("INSERT INTO hits (visitor, at) VALUES (?, ?)", (visitor, at))
            con.execute("DELETE FROM hits WHERE at < ?", (at - 2 * 3600,))

    def hits_since(self, visitor: str, since: float) -> int:
        row = self._con().execute("SELECT count(*) FROM hits WHERE visitor = ? AND at > ?", (visitor, since)).fetchone()
        return int(row[0])


def _pct(sorted_values, q):
    if not sorted_values:
        return None
    return sorted_values[min(len(sorted_values) - 1, int(q * len(sorted_values)))]


def _run(row, events=True) -> dict:
    run = dict(row)
    run["events"] = json.loads(run["events"]) if events else None
    return run
