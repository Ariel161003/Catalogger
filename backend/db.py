"""DuckDB access for the web server: one shared read-only connection, a cursor per request."""
from __future__ import annotations

import datetime as dt
import decimal
import os
import sys
import threading
import time
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "db" / "ingest"))
import handover  # noqa: E402   (db/ingest/handover.py: sharing the database with servers on other PCs)

DB_PATH = Path(os.environ.get("PANDA_DB", ROOT / "db" / "data" / "logs.duckdb"))


class DbUnavailable(RuntimeError):
    pass


class Database:
    def __init__(self, path: Path = DB_PATH):
        self.path = Path(path)
        self._con: duckdb.DuckDBPyConnection | None = None
        self._lock = threading.RLock()
        self._running: set = set()               # cursors with a query running: cut off by close()
        self.unavailable_reason: str | None = None
        self.skew_pad = dt.timedelta(hours=12)
        self._tables: set[str] | None = None     # table names of the open (read-only) database

    # -- lifecycle ---------------------------------------------------------
    def open(self):
        with self._lock:
            if self._con is None:
                self._check_loading()
                # read-only, and no file/network access from SQL (the SQL tab can't read or write files)
                self._con = duckdb.connect(str(self.path), read_only=True,
                                           config={"enable_external_access": False, "lock_configuration": True})
                self.unavailable_reason = None
                # how far the clock corrections can move an event: used to pad ts_utc range filters,
                # so zone-map pruning on the (ts_utc-sorted) events table still works
                pad = self._con.execute("SELECT coalesce(max(abs(skew_seconds)), 0) FROM host_clock").fetchall()[0][0]
                self.skew_pad = dt.timedelta(seconds=pad + 120)
        return self

    def _check_loading(self):
        pc = handover.loading(self.path)
        if pc:
            raise DbUnavailable(f"System {self.path.parent.name} is being loaded by {pc}; try again in a few minutes.")

    def yield_to_load(self) -> bool:
        """Let go of the database if a load (on any PC) asks for it; the next request after it opens it again."""
        if self._con is None or not handover.loading(self.path):
            return False
        self.close(self.unavailable_reason)
        return True

    def close(self, reason: str | None = None):
        with self._lock:
            if self._con is not None:
                # a query still running would keep the file open, and the load waiting for it
                end = time.monotonic() + 15
                while self._running and time.monotonic() < end:
                    for cur in list(self._running):
                        try:
                            cur.interrupt()
                        except duckdb.Error:
                            pass
                    time.sleep(0.05)
                self._con.close()
                self._con = None
            self._tables = None
            self.unavailable_reason = reason

    def cursor(self) -> duckdb.DuckDBPyConnection:
        with self._lock:
            if self._con is None:
                if self.unavailable_reason:
                    raise DbUnavailable(self.unavailable_reason)
                self.open()
            return self._con.cursor()

    # -- queries -----------------------------------------------------------
    def query(self, sql: str, args=(), limit: int | None = None) -> dict:
        t0 = time.perf_counter()
        with self._lock:
            cur = self.cursor()
            con = self._con
            self._running.add(cur)
        try:
            cur.execute(sql, list(args))
            cols = [d[0] for d in cur.description] if cur.description else []
            types = [str(d[1]) for d in cur.description] if cur.description else []
            if limit is None:
                rows = cur.fetchall()
                truncated = False
            else:
                rows = cur.fetchmany(limit + 1)
                truncated = len(rows) > limit
                rows = rows[:limit]
        except duckdb.Error:
            self._check_loading()          # cut off because a load needs the database: say so
            if self._con is not con:
                raise DbUnavailable(self.unavailable_reason or "The database was just reloaded; try again.") from None
            raise
        finally:
            self._running.discard(cur)
            cur.close()
        return {"columns": cols, "types": types, "rows": [[jsonable(v) for v in r] for r in rows],
                "truncated": truncated, "elapsed_ms": round((time.perf_counter() - t0) * 1000)}

    def records(self, sql: str, args=()) -> list[dict]:
        r = self.query(sql, args)
        return [dict(zip(r["columns"], row)) for row in r["rows"]]

    def has_table(self, name: str) -> bool:
        """Whether the database has this table (read once per connection: it is read-only)."""
        if self._tables is None:
            self._tables = {r[0] for r in self.query("SELECT table_name FROM duckdb_tables()")["rows"]}
        return name in self._tables

    def scalar(self, sql: str, args=()):
        r = self.query(sql, args)
        return r["rows"][0][0] if r["rows"] else None


def jsonable(v):
    if v is None or isinstance(v, (str, bool, float)):
        return v
    if isinstance(v, int):
        return v if abs(v) < 2**53 else str(v)
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ", timespec="milliseconds")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return v.total_seconds()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    if isinstance(v, bytes):
        return v.hex()
    return str(v)
