"""Catalogger web server: JSON API over the DuckDB log database + the static web UI.

    python backend/server.py [--config config.toml] [--host dhcp|localhost|all|<ip>] [--port 8600] [--db <file>]

Settings come from config.toml; command-line options override them.
By default it listens on the address this PC got from DHCP (+ localhost) and only answers clients
on that subnet. Standard library + duckdb only (no web framework to install).
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import datetime as dt
import json
import mimetypes
import re
import subprocess
import sys
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from catalog import (BY_ID, CATALOG, LAYERS, NOT_BIT, NOT_BIT_PM, SEVERITIES, BadParam, Where,  # noqa: E402
                     parse_int, parse_ts)
from db import ROOT, Database, DbUnavailable  # noqa: E402
import config  # noqa: E402
from netinfo import pick_dhcp_address  # noqa: E402
import report  # noqa: E402
import sysconfig  # noqa: E402
import important  # noqa: E402
import boots  # noqa: E402
import rca  # noqa: E402

UI_DIR = ROOT / "ui"
INGEST = ROOT / "db" / "ingest" / "ingest.py"
class Systems:
    """One database per system, <folder>/<system>/logs.duckdb, each opened read-only on first use.
    A system being reloaded is offline on its own; the others keep answering."""

    def __init__(self, folder: Path | None = None):
        self.folder = folder
        self.dbs: dict[str, Database] = {}
        self.lock = threading.Lock()

    def path(self, system: str) -> Path:
        return self.folder / str(system) / "logs.duckdb"

    def list(self) -> list[str]:
        if not self.folder or not self.folder.is_dir():
            return []
        return sorted(d.name for d in self.folder.iterdir() if (d / "logs.duckdb").is_file())

    def get(self, system: str) -> Database:
        with self.lock:
            d = self.dbs.get(system)
            if d is None:
                d = self.dbs[system] = Database(self.path(system))
            return d

    def close(self, system: str, reason: str | None):
        self.get(system).close(reason)

    def reopen(self, system: str):
        self.get(system).close(None)          # opens again on the next request


DBS = Systems()

BUCKETS_MIN = [1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720, 1440, 2880, 10080]
GROUP_COLS = {"layer": "layer", "host": "host", "component": "host || ' / ' || component", "sev": "sev"}


# ============================================================================ API handlers
def need_system(q) -> str:
    """Every view of the data is for one system; the UI asks for it on the start screen."""
    s = str(q.get("system") or "").strip()
    if not s:
        raise BadParam("choose a system number first")
    if s not in DBS.list():
        raise BadParam(f"there is no data for system {s}")
    return s


def sys_db(q) -> tuple[str, Database]:
    s = need_system(q)
    return s, DBS.get(s)


def settings_of(system, info=None) -> dict:
    """The system's system.toml (name, which kinds of logs it has); defaults from `info` if there's no file."""
    if info is None:
        try:
            rows = DBS.get(system).records("SELECT * FROM systems WHERE system = ?", [system])
            info = rows[0] if rows else None
        except Exception:  # noqa: BLE001 - the database may be offline during a load
            info = None
    return sysconfig.read(DBS.folder, system, info)


def important_sql(q, system, db):
    """"Hide noise" (important=1): the edge services picked in its list (default: important_services.toml,
    changed by svc_add / svc_drop); None when off."""
    return important.sql(db, system, important.parse_sel(q)) if q.get("important") == "1" else None


def api_important(q):
    """Every edge service per machine, which ones are shown by default (important_services.toml) and with the
    user's selection, and listed ones not found: the "Hide noise" list."""
    system, db = sys_db(q)
    r = important.resolve(db, system, important.parse_sel(q))
    return {"hosts": r["hosts"], "hide_tags": important.hidden_tags(), "file": important.PATH.name}


def data_range(system):
    db = DBS.get(system)
    r = db.query("SELECT min(minute), max(minute) + INTERVAL 1 MINUTE FROM activity_minute WHERE system = ?",
                 [system])["rows"][0]
    return parse_ts(r[0]), parse_ts(r[1])


def api_shown_range(q):
    """First and last minute of the data the UI shows: with "Hide noise" on (important=1), known noise and the
    services left out of its list don't count. What the Reset button and the "of data" quick ranges span."""
    system, db = sys_db(q)
    shown = sysconfig.layers(settings_of(system))
    where = [f"system = ?", f"layer IN ({', '.join('?' * len(shown))})"]
    if q.get("important") == "1":
        where += ["NOT noise", important_sql(q, system, db)]
    r = db.query(f"""SELECT min(minute), max(minute) + INTERVAL 1 MINUTE FROM activity_minute
                     WHERE {' AND '.join(where)}""", [system, *shown])["rows"][0]
    if r[0] is None:                       # nothing left to show: fall back to all the data
        lo, hi = data_range(system)
    else:
        lo, hi = parse_ts(r[0]), parse_ts(r[1])
    return {"from": fmt(lo), "to": fmt(hi), "filtered": q.get("important") == "1"}


def api_systems(q):
    """The systems that have a database, for the start screen."""
    out = []
    for s in DBS.list():
        try:
            rows = DBS.get(s).records("SELECT * FROM systems")
            info = rows[0] if rows else {"system": s}
            try:
                sysconfig.ensure(DBS.folder, s)
            except OSError:
                pass                               # read-only folder: defaults are used
            out.append(info | {"settings": sysconfig.read(DBS.folder, s, info)})
        except DbUnavailable:                      # being reloaded right now
            out.append({"system": s, "busy": True, "settings": sysconfig.read(DBS.folder, s)})
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "Cannot open file" in msg or "lock" in msg.lower():   # a load is writing it (e.g. from the command line)
                out.append({"system": s, "busy": True})
            else:
                out.append({"system": s, "error": msg[:200]})
    return {"systems": out}


def api_meta(q):
    system, db = sys_db(q)
    lo, hi = data_range(system)
    tables = db.records("""SELECT table_name AS name, table_type AS type, estimated_size AS rows
                           FROM duckdb_tables() t RIGHT JOIN information_schema.tables i USING (table_name)
                           WHERE i.table_schema = 'main' ORDER BY type, name""")
    comps = db.records("""SELECT layer, source, host, component, sum(n) AS events
                          FROM activity_minute WHERE system = ? GROUP BY ALL ORDER BY layer, host, component""", [system])
    info = db.records("SELECT * FROM systems WHERE system = ?", [system])[0]
    settings = settings_of(system, info)
    return {"system": system, "system_info": info, "settings": settings,
            # only the layers this system has (system.toml); the UI builds its lanes, map and filters from this
            "layers": sysconfig.layers(settings), "loaded_layers": sorted({c["layer"] for c in comps}),
            "range": {"from": fmt(lo), "to": fmt(hi)}, "severities": SEVERITIES,
            "components": comps, "tables": tables, "db": str(db.path),
            "network": NET.describe() if NET else None,
            "ingest_default_root": CFG.get("ingest", {}).get("default_root", "")}


def pick_bucket(start, end, q) -> int:
    """Bar size in minutes for about `buckets` bars over the range (the timeline and its BIT strip agree)."""
    target = parse_int(q.get("buckets"), 240, 20, 2000)
    span_min = (end - start).total_seconds() / 60
    return next((b for b in BUCKETS_MIN if span_min / b <= target), BUCKETS_MIN[-1])


# bit_status writes one verdict per machine about every 10 s: "Component interrogator ok" /
# "Component analyzer errors: {504, 502}". Only these machine-level verdicts count; sub-components
# such as optic_data_gatherer report a metric that doesn't exist (always 504) and would keep it red.
BIT_VERDICTS = ("interrogator", "analyzer")
BIT_WHO = r"^Component (\S+)"          # which machine the verdict is for
BIT_OK = r"^Component \S+ ok"
BIT_CODES = r"errors: \{(.*)\}"       # "504, 502"


def api_bit_status(q):
    """BIT green / red over time for the whole edge, in the timeline's bars: per bar and machine, how many
    BIT verdicts were ok and how many had errors (with the codes)."""
    system, db = sys_db(q)
    lo, hi = data_range(system)
    start, end = parse_ts(q.get("from")) or lo, parse_ts(q.get("to")) or hi
    if end <= start:
        raise BadParam("'to' must be after 'from'")
    bucket = pick_bucket(start, end, q)
    verdicts = ", ".join("'" + v + "'" for v in BIT_VERDICTS)
    if db.has_table("bit_minute"):
        # summary table built with the others (db/derived.sql): instant
        w = Where(system=q).time(start, end, col="minute", raw=None).add(f'"of" IN ({verdicts})')
        r = db.query(f"""
            SELECT time_bucket(to_minutes(CAST(? AS BIGINT)), minute, TIMESTAMP '2000-01-03') AS b, host,
                   sum(ok) AS ok, sum(bad) AS bad, list_distinct(flatten(list(codes))) AS codes
            FROM bit_minute {w.sql} GROUP BY ALL ORDER BY b, host""", [bucket] + w.args)
    else:
        # databases built before bit_minute existed: read the BIT lines themselves (a few seconds per week).
        # The patterns are fixed constants, written into the SQL: a regex passed as a parameter is much slower.
        w = Where(db.skew_pad, q).time(start, end).add("component = 'bit_status'").add("NOT is_echo")
        w.add("message LIKE 'Component %'").add(f"regexp_extract(message, '{BIT_WHO}', 1) IN ({verdicts})")
        r = db.query(f"""
            SELECT time_bucket(to_minutes(CAST(? AS BIGINT)), t, TIMESTAMP '2000-01-03') AS b, host,
                   count(*) FILTER (regexp_matches(message, '{BIT_OK}')) AS ok,
                   count(*) FILTER (message LIKE '%errors:%') AS bad,
                   list(DISTINCT regexp_extract(message, '{BIT_CODES}', 1)) FILTER (message LIKE '%errors:%') AS codes
            FROM ev {w.sql} GROUP BY ALL ORDER BY b, host""", [bucket] + w.args)
    any_bit = db.scalar("SELECT count(*) > 0 FROM activity_minute WHERE system = ? AND component = 'bit_status'", [system])
    return {"from": fmt(start), "to": fmt(end), "bucket_minutes": bucket, "rows": r["rows"],
            "has_bit": bool(any_bit), "verdicts": list(BIT_VERDICTS)}


def api_switch_boots(q):
    """When each switch was (re)booted (backend/boots.py), and what its logs cover: a reboot before that
    can't be seen in the logs, but show system uptime in the capture gives it anyway."""
    system, db = sys_db(q)
    if "network" not in sysconfig.layers(settings_of(system)):
        return {"switches": [], "network": False}
    return {"switches": boots.per_switch(db, system), "network": True, "pending": not boots.has_table(db)}


def api_timeline(q):
    system, db = sys_db(q)
    lo, hi = data_range(system)
    start = parse_ts(q.get("from")) or lo
    end = parse_ts(q.get("to")) or hi
    if end <= start:
        raise BadParam("'to' must be after 'from'")
    bucket = pick_bucket(start, end, q)
    group = q.get("group") or "layer"
    if group not in GROUP_COLS:
        raise BadParam(f"group must be one of {list(GROUP_COLS)}")
    w = Where(db.skew_pad, q).time(start, end, col="minute", raw=None)
    w.eq("layer", q.get("layer")).eq("host", q.get("host")).eq("component", q.get("component"))
    w.min_sev(q.get("min_sev"))
    if q.get("hide_noise", "1") != "0":
        w.add("NOT noise")
    if imp := important_sql(q, system, db):
        w.add(imp)
    rows = db.query(f"""SELECT time_bucket(to_minutes(CAST(? AS BIGINT)), minute, TIMESTAMP '2000-01-03') AS b,
                               {GROUP_COLS[group]} AS g, sev, sum(n) AS n
                        FROM activity_minute {w.sql} GROUP BY ALL ORDER BY b""", [bucket] + w.args)["rows"]
    return {"from": fmt(start), "to": fmt(end), "bucket_minutes": bucket, "group": group, "rows": rows}


def api_critical(q):
    """Critical events between `from` and `to` (the UI's timeline range; default: the whole data), per
    layer/host/component, plus components that went silent.
    `minutes` (last N minutes before `to`) is still accepted when `from` is not given."""
    system, db = sys_db(q)
    start, end = _crit_window(q, system)
    minutes = max(1, round((end - start).total_seconds() / 60))
    min_sev = "WARNING" if q.get("warnings") == "1" else "ERROR"
    hide_noise = q.get("hide_noise", "1") != "0"
    no_bit = q.get("ignore_bit") == "1"
    bit_sql = f"AND {NOT_BIT}" if no_bit else ""

    # problem counts per component (summary table: fast)
    w = Where(system=q).time(start, end, col="minute", raw=None).min_sev(min_sev)
    if hide_noise:
        w.add("NOT noise")
    if no_bit:
        w.add(NOT_BIT)
    shown = sysconfig.layers(settings_of(system))
    w.add(f"layer IN ({', '.join('?' * len(shown))})", *shown)
    imp = important_sql(q, system, db)
    sel = important.parse_sel(q)
    if imp:
        w.add(imp)
        bit_sql += f" AND {imp}"
    nodes = db.records(f"""
        SELECT layer, host, component,
               coalesce(sum(n) FILTER (sev = 'CRITICAL'), 0) AS critical,
               coalesce(sum(n) FILTER (sev = 'ERROR'), 0) AS errors,
               coalesce(sum(n) FILTER (sev = 'WARNING'), 0) AS warnings,
               min(minute) AS first_seen, max(minute) AS last_seen
        FROM activity_minute {w.sql} GROUP BY ALL
        ORDER BY critical DESC, errors DESC, warnings DESC""", w.args)
    _add_card_errors(db, system, start, end, nodes, shown, imp, sel)

    # every known host, and whether it logged anything in the window
    hosts = db.records("""
        SELECT layer, host, max(minute) AS last_log,
               coalesce(sum(n) FILTER (minute >= ?), 0) AS lines_in_window
        FROM activity_minute WHERE system = ? AND minute <= ? GROUP BY ALL ORDER BY layer, host""", [start, system, end])

    # silent: logged steadily before the window, nothing inside it, while its host kept logging
    lookback = max(minutes * 4, 24 * 60)
    silent = db.records(f"""
        WITH prev AS (
            SELECT layer, host, component, count(DISTINCT minute) AS active_minutes, max(minute) AS last_seen
            FROM activity_minute WHERE system = ? AND minute >= ? AND minute < ? {bit_sql} GROUP BY ALL),
        cur AS (SELECT DISTINCT host, component FROM activity_minute WHERE system = ? AND minute >= ? AND minute <= ?),
        hcur AS (SELECT DISTINCT host FROM activity_minute WHERE system = ? AND minute >= ? AND minute <= ?)
        SELECT p.* FROM prev p SEMI JOIN hcur USING (host) ANTI JOIN cur USING (host, component)
        WHERE p.active_minutes * ? >= 3 * ?          -- would normally have logged in >= 3 minutes of the window
        ORDER BY p.layer, p.host, p.component""",
        [system, start - dt.timedelta(minutes=lookback), start, system, start, end, system, start, end, minutes, lookback])

    return {"from": fmt(start), "to": fmt(end), "minutes": minutes, "min_sev": min_sev,
            "nodes": nodes, "hosts": hosts, "silent": silent}


def _add_card_errors(db, system, start, end, nodes, shown, imp, sel=important.NO_SEL):
    """The interrogator card's "non fatal error: LR COMMUNICATION ERROR" lines are logged below ERROR level, so
    activity_minute leaves them out, but the Edge timeline shows them (hardware markers): count them as
    errors on the map too, so a component on the timeline has a chip."""
    if "edge" not in shown or not db.has_table("marker_minute"):
        return
    rows = db.records("""
        SELECT host, component, sum(n) AS n, min(minute) AS first_seen, max(minute) AS last_seen
        FROM marker_minute WHERE system = ? AND subject = 'lr_comm' AND minute >= date_trunc('minute', CAST(? AS TIMESTAMP))
          AND minute <= ? GROUP BY ALL""", [system, start, end])
    by = {(n["host"], n["component"]): n for n in nodes if n["layer"] == "edge"}
    for r in rows:
        if imp and not important.is_important(r["host"], r["component"], sel):
            continue
        n = by.get((r["host"], r["component"]))
        if n is None:
            n = by[(r["host"], r["component"])] = dict(layer="edge", host=r["host"], component=r["component"], critical=0,
                                                       errors=0, warnings=0, first_seen=r["first_seen"], last_seen=r["last_seen"])
            nodes.append(n)
        else:
            n["first_seen"], n["last_seen"] = min(n["first_seen"], r["first_seen"]), max(n["last_seen"], r["last_seen"])
        n["errors"] += r["n"]
        n["card_errors"] = r["n"]
    nodes.sort(key=lambda n: (-n["critical"], -n["errors"], -n["warnings"]))


def _crit_window(q, system):
    """From / To of the Critical events tab (default: all the data; `minutes` before `to` when no `from`)."""
    lo, hi = data_range(system)
    end = parse_ts(q.get("to")) or hi
    start = parse_ts(q.get("from"))
    if start is None:
        start = end - dt.timedelta(minutes=parse_int(q.get("minutes"), 60, 1, 60 * 24 * 90)) if q.get("minutes") else lo
    if start >= end:
        raise BadParam("'from' must be before 'to'")
    return start, end


def api_critical_timeline(q):
    """The Critical events timeline: errors (warnings with warnings=1) between `from` and `to` in time order,
    repeats of one message on one component collapsed, plus process restarts. Edge machines only (the
    drill-in still looks at the switches upstream of them)."""
    system, db = sys_db(q)
    start, end = _crit_window(q, system)
    r = rca.timeline(db, system, start, end, min_sev="WARNING" if q.get("warnings") == "1" else "ERROR",
                     hide_noise=q.get("hide_noise", "1") != "0", no_bit=q.get("ignore_bit") == "1",
                     imp_sql=important_sql(q, system, db), layers=rca.TIMELINE_LAYERS,
                     sel=important.parse_sel(q))
    return rca.jsonable(dict(r, **{"from": fmt(start), "to": fmt(end)}))


def api_rca(q):
    """Root-cause drill-in for one timeline line: the upstream services' events from `before` minutes
    before `t` to `after` minutes after it (dependency graph: backend/dependencies.toml)."""
    system, db = sys_db(q)
    at = parse_ts(q.get("t"))
    if at is None or not q.get("host") or not q.get("component"):
        raise BadParam("needs t, host and component")
    return rca.jsonable(rca.drill(db, system, q.get("layer") or "edge", q["host"], q["component"], at,
                     kind=q.get("kind") or "problem", tpl=q.get("tpl") or None, before=parse_int(q.get("before"), 15, 1, 240), after=parse_int(q.get("after"), 5, 0, 120),
                     hide_noise=q.get("hide_noise", "1") != "0", no_bit=q.get("ignore_bit") == "1",
                     layers=tuple(sysconfig.layers(settings_of(system)))))


def api_report(q):
    """Summary of the problems between `from` and `to` (default: the whole data), each with what it
    means and what to check. Rules: backend/report_rules.toml."""
    system, db = sys_db(q)
    lo, hi = data_range(system)
    start, end = parse_ts(q.get("from")) or lo, parse_ts(q.get("to")) or hi
    if start >= end:
        raise BadParam("'from' must be before 'to'")
    # the report's Edge part always covers the services picked in the "Hide noise" list (default:
    # important_services.toml); the "Hide noise" button adds the switch filter (hidden tags such as failed SSH logins)
    imp = q.get("important") == "1"
    sel = important.parse_sel(q)
    extra = important.edge_sql(db, system, sel) + (f" AND {important.tag_sql()}" if imp else "")
    r = report.build(db, system, start, end, ignore_bit=q.get("ignore_bit") == "1",
                     layers=tuple(sysconfig.layers(settings_of(system))), extra_sql=extra,
                     drop=frozenset(important.hidden(db, system, sel)), ev_sql=important.tag_sql() if imp else None,
                     sel=sel)
    return {**r, "important": imp}


def api_system_settings(body):
    """Save a system's name and which kinds of logs it has (system.toml). A flag sent as null stays automatic
    (follows the loaded logs); `auto: true` puts both back to automatic."""
    system = need_system(body)
    auto = bool(body.get("auto"))
    flag = lambda k: None if auto or body.get(k) is None else bool(body[k])   # None = automatic  # noqa: E731
    try:
        sysconfig.write(DBS.folder, system, body.get("name", ""), flag("switch_logs"), flag("be_logs"))
    except ValueError as e:
        raise BadParam(str(e)) from None
    report.clear_cache()
    return {"settings": settings_of(system)}


def api_events(q):
    system, db = sys_db(q)
    w = Where(db.skew_pad, q).time(q.get("from"), q.get("to"))
    if q.get("echo") not in ("1", "true"):
        w.add("NOT is_echo")
    w.eq("layer", q.get("layer")).eq("host", q.get("host")).eq("component", q.get("component"))
    w.min_sev(q.get("min_sev")).contains("message", q.get("text"))
    if q.get("hide_noise") == "1":
        w.add("NOT noise")
    if imp := important_sql(q, system, db):
        w.add(imp)
    limit = parse_int(q.get("limit"), 200, 1, 5000)
    offset = parse_int(q.get("offset"), 0, 0)
    order = "DESC" if q.get("order") == "desc" else "ASC"
    r = db.query(f"""SELECT t, layer, host, component, sev, logger, thread, left(message, 2000) AS message,
                            file, line_no, ts_logged, ts_logged_tz
                     FROM ev {w.sql} ORDER BY t {order} LIMIT ? OFFSET ?""", w.args + [limit + 1, offset])
    more = len(r["rows"]) > limit
    r["rows"] = r["rows"][:limit]
    r.update(more=more, offset=offset, limit=limit)
    return r


def api_context(q):
    system, db = sys_db(q)
    host, file, line = q.get("host"), q.get("file"), parse_int(q.get("line_no"))
    t = parse_ts(q.get("t"))
    if not (host and file and line is not None and t):
        raise BadParam("host, file, line_no and t are required")
    n = parse_int(q.get("n"), 30, 1, 500)
    pad = db.skew_pad + dt.timedelta(days=1)
    return db.query("""SELECT t, sev, line_no, logger, thread, message
                       FROM ev WHERE system = ? AND host = ? AND file = ? AND ts_utc BETWEEN ? AND ?
                         AND line_no BETWEEN ? AND ?
                       ORDER BY line_no""", [system, host, file, t - pad, t + pad, line - n, line + n])


def api_catalog(q):
    return {"queries": [c.describe() for c in CATALOG]}


def api_run(qid, body):
    cq = BY_ID.get(qid)
    if not cq:
        raise BadParam(f"unknown query {qid!r}")
    params = dict(body.get("params") or {})
    params["system"], db = sys_db({"system": body.get("system") or params.get("system")})
    for p in cq.params:
        if p.required and params.get(p.name) in (None, ""):
            raise BadParam(f"'{p.label}' is required")
    sql, args = cq.build(params, db.skew_pad)
    r = db.query(sql, args, limit=20000)
    r.update(sql=sql, args=[fmt(a) if isinstance(a, dt.datetime) else a for a in args], chart=cq.chart, title=cq.title)
    return r


def api_sql(body):
    system, db = sys_db(body)
    sql = (body.get("sql") or "").strip().rstrip(";").strip()
    if not sql:
        raise BadParam("empty query")
    limit = parse_int(body.get("limit"), 1000, 1, 50000)
    r = db.query(sql, [], limit=limit)
    r["sql"] = sql
    return r


# ============================================================================ ingest jobs
class IngestJob:
    """Runs db/ingest/ingest.py: parsing happens while the server keeps serving; the server only
    lets go of the database for the (minutes-long) table rebuild at the end."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"running": False, "phase": None, "started": None, "finished": None,
                      "ok": None, "args": None, "log": []}

    def status(self):
        with self.lock:
            s = dict(self.state)
            s["log"] = s["log"][-400:]
            s["now"] = time.time()          # lets the page tell how old the last progress line is
            return s

    def _log(self, line):
        line = line.rstrip("\n")
        with self.lock:
            if line.startswith("@progress "):          # progress marker from ingest.py -> progress bar, not log
                try:
                    pr = json.loads(line[len("@progress "):])
                except ValueError:
                    return
                if pr.get("system"):                     # the loader found which system this folder is
                    self.state["system"] = pr["system"]
                prev = self.state.get("progress") or {}
                if prev.get("stage") != pr.get("stage"):
                    self.state["stage_started"] = time.time()
                pr["elapsed_s"] = round(time.time() - (self.state.get("stage_started") or time.time()))
                pr["at"] = time.time()
                self.state["progress"] = pr
                return
            if line.startswith("@need_system "):         # the folder doesn't say its system: the page asks for it
                try:
                    self.state["need_system"] = json.loads(line[len("@need_system "):]) or {}
                except ValueError:
                    self.state["need_system"] = {}
                return
            if line.startswith("ERROR:"):
                self.state["error"] = line[len("ERROR:"):].strip()
            self.state["log"].append(line)
            del self.state["log"][:-2000]

    def start(self, body):
        mode = body.get("mode") or "full"
        if mode not in ("full", "build", "sql"):
            raise BadParam("mode must be full, build or sql")
        only = body.get("only") or "ana,int,switch,be"
        if not re.fullmatch(r"[a-z,]+", only):
            raise BadParam("bad 'only'")
        root = (body.get("root") or "").strip()
        if mode != "sql" and not root:
            raise BadParam("give the folder that holds Ana / Int / SW-logs / BE logs")
        if mode != "sql" and not Path(root).exists():
            raise BadParam(f"folder not reachable from the server: {root}")
        # the system number the user typed for a folder whose logs don't say it (asked after @need_system)
        given = str(body.get("load_system") or "").strip()
        if given and not re.fullmatch(r"\d{1,9}", given):
            raise BadParam("the system number must be digits, e.g. 1058")
        with self.lock:
            if self.state["running"]:
                raise BadParam("an ingest is already running")
            self.state = {"running": True, "phase": "starting", "started": fmt(dt.datetime.now()),
                          "finished": None, "ok": None, "args": {"mode": mode, "root": root, "only": only}, "log": [],
                          "step": 1, "steps": 2 if mode == "full" else 1, "progress": None, "error": None}
        if mode == "sql":
            self.state["system"] = need_system(body)
        # a folder with only switch logs has nothing to read the system number from: it goes to the open system
        fb = str(body.get("system") or "").strip()
        self.state["fallback"] = fb if re.fullmatch(r"[\w-]{1,32}", fb) else None
        self.state["load_system"] = given or None
        self.state["args"]["load_system"] = given or None
        # full = rebuild the whole database (asked for, or implied by re-parsing everything); otherwise only
        # the new files are added
        full = bool(body.get("full")) or bool(body.get("force"))
        self.state["args"]["full"] = full
        threading.Thread(target=self._run, args=(mode, root, only, bool(body.get("force")), full), daemon=True).start()
        return self.status()

    def _sub(self, args):
        cmd = [sys.executable, str(INGEST)] + args
        self._log("$ " + " ".join(cmd))
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace", cwd=str(ROOT),
                             env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
        for line in p.stdout:
            self._log(line)
        return p.wait()

    def _run(self, mode, root, only, force, full=False):
        ok = False
        try:
            common = ["--root", root, "--only", only] if root else []
            if common and self.state.get("load_system"):
                common += ["--system", self.state["load_system"]]
            if common and self.state.get("fallback"):
                common += ["--fallback-system", self.state["fallback"]]
            if mode == "full":
                with self.lock:
                    self.state["phase"] = "parsing (database still available)"
                if self._sub(common + ["--parse-only"] + (["--force"] if force else [])) != 0:
                    raise RuntimeError(self.state.get("error") or "reading the log files failed")
            with self.lock:
                self.state["phase"] = "rebuilding tables (database offline)"
                self.state["step"] = self.state["steps"]
                self.state["progress"] = {"stage": "build", "pct": 0, "label": "Starting", "elapsed_s": 0}
                self.state["stage_started"] = time.time()
            system = self.state.get("system")
            if not system:
                raise RuntimeError("the system number of this folder is unknown")
            # only this system's database goes offline; every other system keeps working
            DBS.close(system, f"System {system} is being reloaded; try again in a few minutes.")
            try:
                rc = self._sub(["--sql-only", "--system", system] if mode == "sql"
                               else common + ["--build-only"] + (["--full"] if full else []))
            finally:
                DBS.reopen(system)
            ok = rc == 0
        except Exception as e:  # noqa: BLE001
            with self.lock:
                already = f"ERROR: {e}" in self.state["log"]     # ingest.py printed it itself
                self.state["error"] = self.state.get("error") or str(e)
            if not already:
                self._log(f"ERROR: {e}")
        with self.lock:
            self.state.update(running=False, phase="done" if ok else "failed", ok=ok, finished=fmt(dt.datetime.now()))


JOB = IngestJob()


# ============================================================================ HTTP plumbing
def fmt(v):
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ", timespec="seconds")
    return v


GET_ROUTES = {"/api/systems": api_systems, "/api/meta": api_meta, "/api/timeline": api_timeline, "/api/critical": api_critical,
              "/api/critical_timeline": api_critical_timeline, "/api/rca": api_rca,
              "/api/report": api_report, "/api/bit_status": api_bit_status, "/api/switch_boots": api_switch_boots, "/api/important": api_important, "/api/shown_range": api_shown_range,
              "/api/events": api_events, "/api/context": api_context, "/api/catalog": api_catalog,
              "/api/ingest": lambda q: JOB.status()}


class Handler(BaseHTTPRequestHandler):
    server_version = "Catalogger/0.1"

    def log_message(self, fmt_, *args):  # quieter console: one line per API call
        if self.path.startswith("/api/"):
            sys.stderr.write(f"{time.strftime('%H:%M:%S')} {self.client_address[0]:>15} {self.command} {self.path[:150]} -> {args[1] if len(args) > 1 else ''}\n")

    def _refused(self) -> bool:
        """True (and a 403 sent) if this client is outside [network] allowed_clients."""
        if NET is None or NET.allows(self.client_address[0]):
            return False
        sys.stderr.write(f"{time.strftime('%H:%M:%S')} refused {self.client_address[0]} (not in allowed_clients)\n")
        msg = b"Catalogger: this computer is not allowed (see allowed_clients in config.toml on the server).\n"
        self.send_response(HTTPStatus.FORBIDDEN)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        self.wfile.write(msg)
        return True

    def _json(self, obj, status=HTTPStatus.OK):
        data = json.dumps(obj, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _guard(self, fn):
        try:
            self._json(fn())
        except BadParam as e:
            self._json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
        except DbUnavailable as e:
            self._json({"error": str(e), "busy": True}, HTTPStatus.SERVICE_UNAVAILABLE)
        except Exception as e:  # noqa: BLE001  (SQL errors etc. go back to the UI as text)
            traceback.print_exc()
            msg = str(e).split("\n\nLINE")[0] if "duckdb" in type(e).__module__ else f"{type(e).__name__}: {e}"
            self._json({"error": msg}, HTTPStatus.BAD_REQUEST)

    def do_GET(self):
        if self._refused():
            return
        u = urlparse(self.path)
        if u.path in GET_ROUTES:
            q = {k: v[-1] for k, v in parse_qs(u.query).items()}
            return self._guard(lambda: GET_ROUTES[u.path](q))
        if u.path.startswith("/api/"):
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        return self._static(u.path)

    def do_POST(self):
        if self._refused():
            return
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "body must be JSON"}, HTTPStatus.BAD_REQUEST)
        if u.path.startswith("/api/run/"):
            return self._guard(lambda: api_run(u.path.removeprefix("/api/run/"), body))
        if u.path == "/api/sql":
            return self._guard(lambda: api_sql(body))
        if u.path == "/api/ingest":
            return self._guard(lambda: JOB.start(body))
        if u.path == "/api/system_settings":
            return self._guard(lambda: api_system_settings(body))
        return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def _static(self, path):
        rel = path.lstrip("/") or "index.html"
        f = (UI_DIR / rel).resolve()
        if not f.is_relative_to(UI_DIR.resolve()) or not f.is_file():
            f = UI_DIR / "index.html"          # single-page app: unknown paths get the shell
        data = f.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", (mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                         + ("; charset=utf-8" if f.suffix in (".html", ".js", ".css") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)


# ============================================================================ networking
CFG: dict = {}
NET = None


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second server silently bind the same port (requests then go to
    # either one), so there we want a clear "port in use" error instead.
    allow_reuse_address = os.name != "nt"


class Network:
    """Which addresses the server listens on, who may connect, and following DHCP address changes."""

    def __init__(self, net_cfg: dict, host: str, port: int):
        self.cfg = net_cfg
        self.host_mode = host
        self.port = port
        self.lock = threading.Lock()
        self.listeners: dict[str, Server] = {}
        self.dhcp = None            # netinfo.Addr when host_mode == "dhcp"
        self.notes: list[str] = []
        self.allowed: list | None = None

    # -- what to bind ------------------------------------------------------
    def _wanted(self) -> list[str]:
        mode = self.host_mode.strip().lower()
        if mode == "dhcp":
            self.dhcp, self.notes = pick_dhcp_address(self.cfg.get("interface", ""))
            ips = [self.dhcp.ip] if self.dhcp else []
        elif mode == "localhost":
            ips = ["127.0.0.1"]
        elif mode in ("all", "0.0.0.0"):
            ips = ["0.0.0.0"]
        else:
            ipaddress.ip_address(self.host_mode)          # validates a fixed address
            ips = [self.host_mode]
        if (self.cfg.get("also_localhost", False) or not ips) and "0.0.0.0" not in ips and "127.0.0.1" not in ips:
            if not ips:
                self.notes.append("no network address found: serving on localhost only until one appears")
            ips.append("127.0.0.1")
        return ips

    def _compute_allowed(self):
        entries = self.cfg.get("allowed_clients", ["auto"])
        if not entries:
            self.allowed = None                            # everyone
            return
        nets = [ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128")]
        for e in entries:
            if str(e).lower() == "auto":
                if self.dhcp:
                    nets.append(self.dhcp.network)
                elif self.host_mode.lower() not in ("dhcp", "localhost"):
                    from netinfo import all_addresses
                    nets += [a.network for a in all_addresses() if not a.link_local]
            else:
                nets.append(ipaddress.ip_network(str(e), strict=False))
        self.allowed = nets

    def allows(self, ip: str) -> bool:
        if self.allowed is None:
            return True
        try:
            a = ipaddress.ip_address(ip.removeprefix("::ffff:"))
        except ValueError:
            return False
        return any(a in n for n in self.allowed if n.version == a.version)

    # -- binding -----------------------------------------------------------
    def _bind(self, ip: str):
        try:
            srv = Server((ip, self.port), Handler)
        except OSError as e:
            if getattr(e, "winerror", None) == 10048 or e.errno in (98, 48, 10048):
                raise SystemExit(f"Port {self.port} on {ip} is already in use - is Catalogger already running "
                                 f"(e.g. from PyCharm)? Stop it, or set [network] port in config.toml.")
            if getattr(e, "winerror", None) == 10049 or e.errno == 99:
                raise SystemExit(f"{ip} is not an address of this PC. Check [network] host in config.toml.")
            raise
        threading.Thread(target=srv.serve_forever, name=f"http-{ip}", daemon=True).start()
        self.listeners[ip] = srv

    def _unbind(self, ip: str):
        srv = self.listeners.pop(ip, None)
        if srv:
            srv.shutdown()
            srv.server_close()

    def start(self):
        with self.lock:
            for ip in self._wanted():
                self._bind(ip)
            self._compute_allowed()

    def recheck(self) -> str | None:
        """Re-detect the DHCP address; move the listener if it changed. Returns a log line or None."""
        if self.host_mode.lower() != "dhcp":
            return None
        with self.lock:
            old = self.dhcp.ip if self.dhcp else None
            new_addr, notes = pick_dhcp_address(self.cfg.get("interface", ""))
            new = new_addr.ip if new_addr else None
            if new == old:
                return None
            if old:
                self._unbind(old)
            self.dhcp, self.notes = new_addr, notes
            if new:
                try:
                    self._bind(new)
                except SystemExit as e:
                    self.notes.append(str(e))
            # localhost: kept if configured; otherwise only as a stand-in while there is no network address
            want_local = self.cfg.get("also_localhost", False) or not (set(self.listeners) - {"127.0.0.1"})
            if want_local and "127.0.0.1" not in self.listeners:
                self._bind("127.0.0.1")
            elif not want_local and "127.0.0.1" in self.listeners:
                self._unbind("127.0.0.1")
            self._compute_allowed()
            return f"DHCP address changed {old} -> {new}" + ("" if new else " (no network address; serving on localhost until one comes back)")

    def shutdown(self):
        with self.lock:
            for ip in list(self.listeners):
                self._unbind(ip)

    # -- reporting ---------------------------------------------------------
    def urls(self) -> list[str]:
        out = []
        for ip in self.listeners:
            if ip == "0.0.0.0":
                from netinfo import all_addresses
                out += [f"http://{a.ip}:{self.port}" for a in all_addresses() if not a.link_local]
                out.append(f"http://localhost:{self.port}")
            else:
                out.append(f"http://{'localhost' if ip == '127.0.0.1' else ip}:{self.port}")
        return out

    def local_url(self) -> str:
        return next((u for u in self.urls() if "localhost" in u), self.urls()[0])

    def describe(self) -> dict:
        return {"mode": self.host_mode, "urls": self.urls(), "dhcp": str(self.dhcp) if self.dhcp else None,
                "allowed": "everyone" if self.allowed is None else [str(n) for n in self.allowed if n.version == 4],
                "notes": self.notes}


# summary tables added after the first databases were built: created once, on start-up, if missing
LATER_SUMMARIES = {"bit_minute": "the BIT status table", "switch_boots": "the switch reboot table",
                   "problem_minute": "the critical-events timeline table",
                   "marker_minute": "the timeline markers table (AMQP availability, recorder starts)",
                   "activity_minute": "the per-minute activity table"}
# summary tables that gained a column later: rebuilt once if a database's copy doesn't have it
LATER_COLUMNS = {"activity_minute": "tag", "problem_minute": "tag"}   # switch tag ("Important logs only")


def add_summaries(path: Path, tables: list[str]):
    """Databases built before these summary tables existed get them once, on start-up. Only those statements
    of db/derived.sql run (seconds), not the whole Refresh summaries. New loads build them anyway."""
    sys.path.insert(0, str(INGEST.parent))
    import ingest        # db/ingest/ingest.py: opens the database for writing with the memory settings
    import incremental   # splits derived.sql into its statements
    stmts = incremental.derived_statements((ROOT / "db" / "derived.sql").read_text(encoding="utf-8"))
    con = ingest.open_db(Path(path))
    try:
        for kind, name, stmt in stmts:          # the views / macros the tables are built from
            if kind in ("VIEW", "MACRO"):
                con.execute(stmt)
        for kind, name, stmt in stmts:
            if kind == "TABLE" and name in tables:
                print(f"  {path.parent.name}: adding {LATER_SUMMARIES[name]} (once) ...", end=" ", flush=True)
                t0 = time.time()
                con.execute(stmt)
                print(f"done in {time.time() - t0:.0f} s", flush=True)
        con.execute("CHECKPOINT")
    finally:
        con.close()


def upgrade_database(path: Path, default_system: str):
    """A database built by an older version (no `system` column / `systems` table) is upgraded once,
    before the server opens it read-only: existing rows get `default_system`."""
    import duckdb
    con = duckdb.connect(str(path), read_only=True)
    try:
        ok = con.execute("""SELECT (SELECT count(*) FROM information_schema.tables WHERE table_name = 'systems')
                                 + (SELECT count(*) FROM information_schema.columns
                                    WHERE table_name = 'events' AND column_name = 'system')""").fetchall()[0][0] == 2
        have = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        cols = {r for r in con.execute("SELECT table_name, column_name FROM information_schema.columns").fetchall()}
    finally:
        con.close()
    missing = [t for t in LATER_SUMMARIES if t not in have
               or (t in LATER_COLUMNS and (t, LATER_COLUMNS[t]) not in cols)]
    if ok and missing:
        add_summaries(path, missing)
    if ok:
        return
    print(f"Upgrading the database for system numbers (existing data -> system {default_system}); "
          f"this takes a minute or two, once ...", flush=True)
    sys.path.insert(0, str(INGEST.parent))
    import ingest   # db/ingest/ingest.py
    con = ingest.open_db(Path(path))
    try:
        ingest.apply_sql(con, default_system)
        con.execute("CHECKPOINT")
    finally:
        con.close()
    print("Upgrade done.", flush=True)


def main(argv=None, launcher=False):
    global CFG, NET
    ap = argparse.ArgumentParser(description="Catalogger web server")
    ap.add_argument("--config", default=None, help="settings file (default: config.toml next to this project)")
    ap.add_argument("--host", default=None, help="dhcp | localhost | all | <ip>  (overrides config)")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--data", default=None, help="folder with one sub-folder per system (default: [database] folder)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser (start.py only)")
    a = ap.parse_args(argv)

    CFG = config.load(a.config)
    net = CFG["network"]
    DBS.folder = config.resolve(a.data or CFG["database"].get("folder", "db/data/systems"))
    for system in DBS.list():                       # older databases get their system columns once
        try:
            upgrade_database(DBS.path(system), system)
        except Exception as e:  # noqa: BLE001      (e.g. a load is writing this system right now)
            print(f"  note: system {system} not checked now ({str(e).splitlines()[0][:120]})", flush=True)

    NET = Network(net, a.host or net["host"], a.port or int(net["port"]))
    NET.start()
    print(f"Catalogger  (config: {CFG['_path'] or 'built-in defaults'}, data: {DBS.folder})")
    print(f"  systems: {', '.join(DBS.list()) or 'none yet - load a folder from the Data tab'}")
    if NET.dhcp:
        print(f"  DHCP address: {NET.dhcp}")
    for n in NET.notes:
        print(f"  note: {n}")
    for u in NET.urls():
        print(f"  open: {u}")
    d = NET.describe()
    print(f"  allowed clients: {d['allowed'] if isinstance(d['allowed'], str) else ', '.join(d['allowed'])}", flush=True)

    if launcher and CFG["app"].get("open_browser", True) and not a.no_browser:
        import webbrowser
        threading.Timer(1.0, webbrowser.open, [NET.local_url()]).start()

    every = int(net.get("recheck_ip_seconds") or 0)
    try:
        while True:
            time.sleep(every if every > 0 else 3600)
            if every > 0:
                msg = NET.recheck()
                if msg:
                    print(f"{time.strftime('%H:%M:%S')} {msg}; now serving " + ", ".join(NET.urls()), flush=True)
    except KeyboardInterrupt:
        print("stopping")
    finally:
        NET.shutdown()


if __name__ == "__main__":
    main()
