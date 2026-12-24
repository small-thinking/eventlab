"""One SQLite file per desk. Single writer process, concurrent dashboard readers."""

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, ticker TEXT UNIQUE NOT NULL, market TEXT NOT NULL,
    status TEXT NOT NULL, due_at INTEGER NOT NULL, attempts INTEGER DEFAULT 0,
    reason TEXT NOT NULL, failures INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS due ON jobs(status, due_at);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, title TEXT NOT NULL,
    created_at INTEGER NOT NULL, reason TEXT NOT NULL, action TEXT NOT NULL,
    probability REAL, market_probability REAL, features TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY, venue TEXT NOT NULL, ticker TEXT UNIQUE NOT NULL,
    event TEXT NOT NULL, title TEXT NOT NULL, side TEXT NOT NULL, quantity INTEGER NOT NULL,
    price REAL NOT NULL, cost REAL NOT NULL, fee REAL NOT NULL, created_at INTEGER NOT NULL,
    status TEXT NOT NULL, pnl REAL, probability REAL NOT NULL, settled_at INTEGER
);
CREATE TABLE IF NOT EXISTS outcomes (ticker TEXT PRIMARY KEY, outcome INTEGER, settled_at INTEGER);
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, result TEXT NOT NULL);
"""


def encode(data):
    return json.dumps(data, allow_nan=False, separators=(",", ":"))


class Store:
    def __init__(self, path: Path | str = ":memory:"):
        self.db = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return default if row is None else json.loads(row[0])

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(value)))

    def recover(self):
        # Process lock held by caller; no active worker remains after a restart.
        with self.db:
            self.db.execute(
                "UPDATE jobs SET status='pending', reason='Restarted' WHERE status='running'"
            )

    def enqueue(self, m, now):
        if m["as_of"] > now or m["created_at"] > now:
            raise ValueError("future market snapshot")
        if m.get("outcome") is not None or m["status"] in {"closed", "settled"}:
            return
        ticker = m["ticker"]
        row = self.db.execute("SELECT * FROM jobs WHERE ticker=?", (ticker,)).fetchone()
        if row is None:
            self.db.execute(
                """INSERT INTO jobs(ticker,market,status,due_at,reason)
                VALUES(?,?,'pending',?,'New market')""",
                (ticker, encode(m), max(now, m["opens_at"])),
            )
            return
        prev = json.loads(row["market"])
        if prev["as_of"] >= m["as_of"]:
            return
        self.db.execute("UPDATE jobs SET market=? WHERE ticker=?", (encode(m), ticker))
        # Delay is binding. Skips and filled orders remain terminal.
        if row["status"] == "done" and any(
            prev.get(k) != m.get(k)
            for k in ("yes_ask", "no_ask", "rules", "status", "yes_size", "no_size")
        ):
            self.wake(ticker, now, "Updated quote")

    def wake(self, ticker, now, reason):
        self.db.execute(
            """UPDATE jobs SET status='pending',due_at=?,reason=?
            WHERE ticker=? AND status='done' AND NOT EXISTS
            (SELECT 1 FROM orders WHERE ticker=jobs.ticker)
            AND NOT EXISTS (SELECT 1 FROM outcomes WHERE ticker=jobs.ticker)""",
            (now, reason, ticker),
        )

    def claim(self, now):
        with self.db:
            return self.db.execute(
                """UPDATE jobs SET status='running',attempts=attempts+1
                WHERE id=(SELECT id FROM jobs WHERE status IN ('pending','deferred')
                AND due_at<=? ORDER BY due_at,id LIMIT 1) RETURNING *""",
                (now,),
            ).fetchone()

    def failure(self, job, now, message):
        tries = job["failures"] + 1
        with self.db:
            self.db.execute(
                """UPDATE jobs SET status=?,reason=?,due_at=?,failures=? WHERE id=?""",
                (
                    "deferred" if tries < 3 else "failed",
                    message,
                    now + 60 * 2 ** (tries - 1),
                    tries,
                    job["id"],
                ),
            )

    def settle(self, ticker, outcome, now):
        if outcome not in (0, 1):
            raise ValueError("not a binary result")
        existing = self.db.execute(
            "SELECT outcome FROM outcomes WHERE ticker=?", (ticker,)
        ).fetchone()
        if existing and existing[0] != outcome:
            raise ValueError("conflicting settlement")
        self.db.execute("INSERT OR IGNORE INTO outcomes VALUES(?,?,?)", (ticker, outcome, now))
        self.db.execute(
            """UPDATE jobs SET status='skipped',reason='Resolved before decision'
            WHERE ticker=? AND status IN ('pending','deferred')""",
            (ticker,),
        )
        won = "YES" if outcome else "NO"
        self.db.execute(
            """UPDATE orders SET settled_at=?,
            status=CASE WHEN side=? THEN 'won' ELSE 'lost' END,
            pnl=round((CASE WHEN side=? THEN quantity ELSE 0 END)-cost,6)
            WHERE ticker=? AND status='open'""",
            (now, won, won, ticker),
        )

    def portfolio(self):
        pnl, exposure = self.db.execute("""SELECT coalesce(sum(pnl),0),
            coalesce(sum(CASE WHEN status='open' THEN cost ELSE 0 END),0) FROM orders""").fetchone()
        return dict(
            initial=1000,
            cash=round(1000 + pnl - exposure, 6),
            exposure=round(exposure, 6),
            equity=round(1000 + pnl, 6),
            pnl=round(pnl, 6),
        )

    def queue(self):
        result = []
        for row in self.db.execute("""SELECT * FROM jobs ORDER BY
                CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 WHEN 'deferred' THEN 2
                WHEN 'failed' THEN 3 ELSE 4 END, due_at, id"""):
            job = dict(row)
            market = json.loads(job.pop("market"))
            job.update(
                {
                    k: market.get(k)
                    for k in (
                        "venue",
                        "event",
                        "title",
                        "category",
                        "yes_ask",
                        "no_ask",
                        "as_of",
                        "closes_at",
                        "volume",
                    )
                }
            )
            result.append(job)
        return result

    def orders(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM orders ORDER BY id DESC")]

    def decisions(self):
        return [
            {**row, "features": json.loads(row["features"])}
            for row in self.db.execute("SELECT * FROM decisions ORDER BY id DESC")
        ]

    def runs(self):
        return [
            dict(json.loads(row["result"]), id=row["id"])
            for row in self.db.execute("SELECT * FROM runs ORDER BY id DESC")
        ]

    def save_run(self, run):
        with self.db:
            return self.db.execute("INSERT INTO runs(result) VALUES(?)", (encode(run),)).lastrowid
