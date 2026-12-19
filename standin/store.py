"""Persistent state in SQLite: the send log and runtime settings (dry run, auto mode...)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    batch TEXT NOT NULL,
    seed TEXT,
    slot TEXT NOT NULL,
    location_id INTEGER NOT NULL,
    location TEXT NOT NULL,
    item TEXT,
    receiver TEXT,
    receiver_slot INTEGER,
    classification TEXT,
    sphere INTEGER,
    source TEXT NOT NULL,          -- manual | sphere | unblock | auto
    dry_run INTEGER NOT NULL,
    status TEXT NOT NULL,          -- pending | sent | dry_run | failed | unconfirmed
    error TEXT
);
CREATE INDEX IF NOT EXISTS sends_ts ON sends(ts);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- settings

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))

    # -- send log

    def log_sends(self, rows: list[dict[str, Any]]) -> list[int]:
        cols = ("ts", "batch", "seed", "slot", "location_id", "location", "item", "receiver", "receiver_slot",
                "classification", "sphere", "source", "dry_run", "status", "error")
        ids = []
        with self._lock:
            self._db.execute("BEGIN")
            try:
                for r in rows:
                    cur = self._db.execute(f"INSERT INTO sends({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                           tuple(r.get(c) for c in cols))
                    ids.append(int(cur.lastrowid or 0))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return ids

    def update_status(self, ids: list[int], status: str, error: str | None = None) -> None:
        if not ids:
            return
        with self._lock:
            self._db.execute(f"UPDATE sends SET status = ?, error = ? WHERE id IN ({','.join('?' * len(ids))})",
                             (status, error, *ids))

    def recent_sends(self, limit: int = 200, source: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM sends"
        args: list[Any] = []
        if source:
            q += " WHERE source = ?"
            args.append(source)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [dict(r) for r in self._db.execute(q, args).fetchall()]

    def count_sends_since(self, since: float, *, source: str | None = None,
                          statuses: tuple[str, ...] = ("sent",)) -> int:
        q = f"SELECT COUNT(*) FROM sends WHERE ts >= ? AND status IN ({','.join('?' * len(statuses))})"
        args: list[Any] = [since, *statuses]
        if source:
            q += " AND source = ?"
            args.append(source)
        with self._lock:
            return int(self._db.execute(q, args).fetchone()[0])


    def nth_newest_send_ts(self, n: int, since: float, *, source: str | None = None,
                           statuses: tuple[str, ...] = ("sent",)) -> float | None:
        """Timestamp of the n-th newest matching send (1 = newest) within the window, if any."""
        q = f"SELECT ts FROM sends WHERE ts >= ? AND status IN ({','.join('?' * len(statuses))})"
        args: list[Any] = [since, *statuses]
        if source:
            q += " AND source = ?"
            args.append(source)
        q += " ORDER BY ts DESC LIMIT 1 OFFSET ?"
        args.append(n - 1)
        with self._lock:
            row = self._db.execute(q, args).fetchone()
        return float(row[0]) if row else None


def now() -> float:
    return time.time()
