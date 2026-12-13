"""Incremental build: add only the newly parsed files to a system's database.

A full build recreates `events` (and http_access, win_events) from every parsed file, recomputes the stored
columns on every row and rebuilds every summary table: 10+ minutes for a big system, even for three switch
files. Here only the new staging files are appended:

  * `loaded_files` records which staging files are in the database (name, size, modification time). A file
    whose size or time changed (re-parsed) has its old rows replaced. Databases built before this table
    existed are matched once against their rows (bootstrap).
  * new rows get their stored columns (t, sev, noise) on the way in; switch lines are de-duplicated against
    the lines of the same switches already in the database (captures repeat the same messages).
  * if a switch's clock correction changes (a newer capture), only that switch's rows get a new `t`.
  * per-minute summaries (activity_minute, bit_minute, problem_minute, marker_minute) are recomputed only for the hosts and minutes the new
    rows touch; the small summary tables are rebuilt.

Anything unusual (no events table yet, views.sql never applied, --force) falls back to the full build.
"""
from __future__ import annotations

import datetime as dt
import re
import time
from pathlib import Path

TABLES = ("events", "http_access", "win_events")
DERIVED_INCREMENTAL = ("activity_minute", "bit_minute", "problem_minute", "marker_minute")   # rebuilt per host + minute range


def _q(s) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _exists(con, table: str) -> bool:
    return con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [table]).fetchone()[0] > 0


def _cols(con, table: str) -> dict[str, str]:
    return {r[0]: r[1] for r in con.execute(f"DESCRIBE {table}").fetchall()}


def _sig(p: Path) -> tuple[int, int]:
    st = p.stat()
    return st.st_size, int(st.st_mtime)


def staged_files(staging: Path, table: str) -> list[Path]:
    return sorted((staging / table).glob("*.parquet"))


def ensure_table(con):
    con.execute("""CREATE TABLE IF NOT EXISTS loaded_files (tbl VARCHAR, name VARCHAR, size BIGINT, mtime BIGINT,
                   loaded_at TIMESTAMP, PRIMARY KEY (tbl, name))""")


def record_all(con, staging: Path):
    """After a full build: every staging file is in the database."""
    ensure_table(con)
    con.execute("DELETE FROM loaded_files")
    now = dt.datetime.now()
    rows = [(t, p.name, *_sig(p), now) for t in TABLES for p in staged_files(staging, t)]
    if rows:
        con.executemany("INSERT INTO loaded_files VALUES (?, ?, ?, ?, ?)", rows)


def _bootstrap(con, staging: Path):
    """A database built before loaded_files existed: a staging file counts as loaded when the rows of one of
    its files (same source, host and file name) are in the table. One pass per table, a few seconds."""
    print("first incremental load of this database: finding which parsed files it already holds ...", flush=True)
    t0 = time.time()
    ensure_table(con)
    now = dt.datetime.now()
    for tbl in TABLES:
        files = staged_files(staging, tbl)
        if not files or not _exists(con, tbl):
            continue
        lst = "[" + ", ".join(_q(p.as_posix()) for p in files) + "]"
        hit = {Path(r[0]).name for r in con.execute(f"""
            WITH s AS (SELECT DISTINCT filename AS fn, source, host, file
                       FROM read_parquet({lst}, filename = true, union_by_name = true)),
                 e AS (SELECT DISTINCT source, host, file FROM {tbl})
            SELECT DISTINCT fn FROM s
            WHERE EXISTS (SELECT 1 FROM e WHERE e.source IS NOT DISTINCT FROM s.source
                          AND e.host IS NOT DISTINCT FROM s.host AND e.file IS NOT DISTINCT FROM s.file)""").fetchall()}
        rows = [(tbl, p.name, *_sig(p), now) for p in files if p.name in hit]
        if rows:
            con.executemany("INSERT OR REPLACE INTO loaded_files VALUES (?, ?, ?, ?, ?)", rows)
    print(f"  done in {time.time() - t0:.0f} s", flush=True)


def plan(con, staging: Path) -> dict | None:
    """{table: {"new": [paths], "changed": [paths]}}, or None when only a full build will do."""
    if not _exists(con, "events"):
        return None
    if not {"t", "sev", "noise"} <= set(_cols(con, "events")):
        return None                                   # views.sql never applied: the full build sets it up
    if not con.execute("SELECT count(*) FROM duckdb_functions() WHERE function_name IN ('sev_of', 'is_noise')").fetchone()[0]:
        return None
    if not _exists(con, "loaded_files") or not con.execute("SELECT count(*) FROM loaded_files").fetchone()[0]:
        _bootstrap(con, staging)
    known = {(r[0], r[1]): (r[2], r[3]) for r in con.execute("SELECT tbl, name, size, mtime FROM loaded_files").fetchall()}
    out = {}
    for tbl in TABLES:
        new, changed = [], []
        for p in staged_files(staging, tbl):
            k = known.get((tbl, p.name))
            if k is None:
                new.append(p)
            elif tuple(k) != _sig(p):
                changed.append(p)
        if new or changed:
            out[tbl] = {"new": new, "changed": changed}
    return out


def append(con, tbl: str, files: dict, default_system: str, utc: str) -> list[tuple]:
    """Append the new / changed staging files of one table. Returns [(system, host, min t, max t, rows)]."""
    paths = files["new"] + files["changed"]
    lst = "[" + ", ".join(_q(p.as_posix()) for p in paths) + "]"
    src = f"read_parquet({lst}, union_by_name = true)"
    cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()}
    sysx = f"coalesce(system, {_q(default_system)})" if "system" in cols else _q(default_system)
    excl = "system, ts, tz" if "system" in cols else "ts, tz"

    # re-parsed files: their old rows go first
    be_chg = [p for p in files["changed"] if p.name.startswith("be_")]
    other_chg = [p for p in files["changed"] if not p.name.startswith("be_")]
    if other_chg:
        chg = "[" + ", ".join(_q(p.as_posix()) for p in other_chg) + "]"
        con.execute(f"""DELETE FROM {tbl} WHERE (source, host, file) IN (
                            SELECT DISTINCT source, host, file FROM read_parquet({chg}, union_by_name = true))""")
    if be_chg and tbl == "events":
        # a BE file is one day of a snapshot, re-exported when a newer snapshot has more of that day; its
        # pods (`file`) run over many days, so only the rows of that day go: matched line by line
        chg = "[" + ", ".join(_q(p.as_posix()) for p in be_chg) + "]"
        con.execute(f"""DELETE FROM events WHERE source = 'be' AND (host, file, line_no, ts_logged) IN (
                            SELECT DISTINCT host, file, line_no, ts FROM read_parquet({chg}, union_by_name = true))""")

    # The new rows go straight from the parquet files into the table in ONE streaming INSERT ... SELECT.
    # (Materialising them in temp tables first, three times, then inserting made a day of edge logs ~3.5x
    # slower: 80 M rows meant copying and spilling ~10 GB several times before the real insert.)
    # Only switch lines, which are few, go through a temp table, for their de-duplication.
    if tbl == "events":
        base = f"""SELECT {sysx} AS system, * EXCLUDE ({excl}), ts AS ts_logged, tz AS ts_logged_tz, {utc} AS ts_utc
                   FROM {src}"""

        def stored(rel: str) -> str:
            # stored columns, as views.sql sets them (t with the host's current clock correction)
            return f"""SELECT n.*, n.ts_utc + to_microseconds(CAST(coalesce(h.skew_seconds, 0) * 1e6 AS BIGINT)) AS t,
                       sev_of(n.level, n.source, n.tag) AS sev, is_noise(n.source, n.tag, n.component, n.message) AS noise
                FROM {rel} n LEFT JOIN host_clock h ON h.system = n.system AND h.host = n.host"""

        # switch captures repeat the same messages: keep one of each, and none that the database already has
        con.execute(f"CREATE OR REPLACE TEMP TABLE new_switch AS SELECT * FROM ({base}) WHERE source = 'switch'")
        key = "system, host, ts_logged, logger, pid, tag, message, repeat_count"
        con.execute(f"""CREATE OR REPLACE TEMP TABLE new_switch AS
            WITH sw AS (SELECT * EXCLUDE (rn) FROM (
                            SELECT *, row_number() OVER (PARTITION BY {key} ORDER BY file, line_no) AS rn
                            FROM new_switch) WHERE rn = 1),
                 old AS (SELECT {key} FROM events
                         WHERE source = 'switch' AND host IN (SELECT DISTINCT host FROM new_switch))
            SELECT * FROM sw WHERE NOT EXISTS (
                SELECT 1 FROM old o WHERE o.system = sw.system AND o.host = sw.host AND o.ts_logged = sw.ts_logged
                  AND o.logger IS NOT DISTINCT FROM sw.logger AND o.pid IS NOT DISTINCT FROM sw.pid
                  AND o.tag IS NOT DISTINCT FROM sw.tag AND o.message IS NOT DISTINCT FROM sw.message
                  AND o.repeat_count IS NOT DISTINCT FROM sw.repeat_count)""")
        selects = [stored(f"(SELECT * FROM ({base}) WHERE source IS DISTINCT FROM 'switch')"), stored("new_switch")]
    elif tbl == "http_access":
        selects = [f"SELECT {sysx} AS system, * EXCLUDE ({excl}), ts AS ts_utc FROM {src}"]
    else:
        selects = [f"SELECT {sysx} AS system, * EXCLUDE ({excl}), ts AS ts_logged, {utc} AS ts_utc FROM {src}"]

    aff, n = [], 0
    for sel in selects:
        if tbl == "events":     # the hosts and time ranges the summaries must recompute (re-reads the parquet: seconds)
            aff += con.execute(f"""SELECT system, host, min(t), max(t), count(*) FROM ({sel})
                                   WHERE t IS NOT NULL GROUP BY ALL""").fetchall()
        if not _exists(con, tbl):
            con.execute(f"CREATE TABLE {tbl} AS {sel} ORDER BY ts_utc")
            n += con.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0]
            continue
        have = _cols(con, tbl)
        for c, typ in {r[0]: r[1] for r in con.execute(f"DESCRIBE {sel}").fetchall()}.items():
            if c not in have:                               # a newer parser may add columns
                con.execute(f'ALTER TABLE {tbl} ADD COLUMN "{c}" {typ}')
        n += con.execute(f"INSERT INTO {tbl} BY NAME {sel} ORDER BY ts_utc").fetchone()[0]
    con.execute("DROP TABLE IF EXISTS new_switch")
    now = dt.datetime.now()
    con.executemany("INSERT OR REPLACE INTO loaded_files VALUES (?, ?, ?, ?, ?)",
                    [(tbl, p.name, *_sig(p), now) for p in paths])
    print(f"  {tbl}: {len(files['new'])} new + {len(files['changed'])} re-parsed files -> {n:,} rows added", flush=True)
    return aff


def retime_hosts(con, hosts: list[tuple[str, str]]):
    """Hosts whose clock correction changed: their stored `t` (all rows) follows."""
    for system, host in hosts:
        con.execute("""UPDATE events e SET t = e.ts_utc + to_microseconds(CAST(coalesce(h.skew_seconds, 0) * 1e6 AS BIGINT))
                       FROM host_clock h WHERE e.system = ? AND e.host = ? AND h.system = e.system AND h.host = e.host""",
                    [system, host])


# ------------------------------------------------------------------ summaries
def derived_statements(sql: str) -> list[tuple[str, str, str]]:
    """db/derived.sql split into [(kind 'VIEW'|'TABLE'|'MACRO', name, statement)] in file order."""
    out = []
    for m in re.finditer(r"CREATE OR REPLACE (VIEW|TABLE|MACRO) (\w+)(.*?);[ \t]*(?:\n|$)", sql, re.S):
        out.append((m[1], m[2], m[0].strip()))
    return out


def refresh_summaries(con, derived_sql: str, affected: list[tuple], whole_hosts: set[tuple[str, str]]):
    """activity_minute / bit_minute: only the hosts and minutes in `affected` [(system, host, t_from, t_to)]
    (whole_hosts: every minute of those hosts). Every other summary table: rebuilt (they are small)."""
    stmts = derived_statements(derived_sql)
    for kind, name, stmt in stmts:          # views and macros first: the per-minute tables are built from them
        if kind in ("VIEW", "MACRO"):
            con.execute(stmt)
    ranges = {}
    for system, host, a, b in affected:
        if (system, host) in whole_hosts:
            continue
        lo, hi = ranges.get((system, host), (a, b))
        ranges[(system, host)] = (min(lo, a), max(hi, b))
    conds = [f"(system = {_q(s)} AND host = {_q(h)})" for s, h in sorted(whole_hosts)]
    conds += [f"(system = {_q(s)} AND host = {_q(h)} AND minute BETWEEN date_trunc('minute', TIMESTAMP {_q(a)}) "
              f"AND date_trunc('minute', TIMESTAMP {_q(b)}))" for (s, h), (a, b) in sorted(ranges.items())]
    for kind, name, stmt in stmts:
        if kind != "TABLE":
            continue
        if name in DERIVED_INCREMENTAL and _exists(con, name) and _exists(con, f"{name}_src"):
            if conds:
                where = " OR ".join(conds)
                t0 = time.time()
                con.execute(f"DELETE FROM {name} WHERE {where}")
                con.execute(f"INSERT INTO {name} BY NAME SELECT * FROM {name}_src WHERE {where}")
                print(f"  {name}: recomputed {len(conds)} host range(s) in {time.time() - t0:.0f} s", flush=True)
        else:
            t0 = time.time()
            con.execute(stmt)
            print(f"  {name}: rebuilt in {time.time() - t0:.0f} s", flush=True)
