"""Built-in, user-friendly queries.

Each query declares its parameters (rendered as a form in the UI) and a builder that turns the
parameter values into SQL + bound arguments. Values are always passed as bound `?` arguments,
never pasted into the SQL text.

To add a query: write a builder function and add a CatalogQuery(...) to CATALOG at the bottom.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, field
from typing import Callable

SEVERITIES = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
SEV_RANK = {s: i for i, s in enumerate(SEVERITIES)}
LAYERS = ["network", "edge", "backend"]

# BIT (built-in test) processes: bit_status, bit_test, bit_system, interrogator_services_bit, ...
# NOT_BIT works on any table with a component column (activity_minute too); NOT_BIT_EV also drops
# supervisor's own lines about those processes ("process 'bit_test' stopped ...") and needs `message`.
NOT_BIT = r"NOT (component ILIKE 'bit\_%' ESCAPE '\' OR component ILIKE '%\_bit' ESCAPE '\')"
NOT_BIT_EV = NOT_BIT + r" AND NOT (component = 'supervisor' AND regexp_matches(message, 'process ''(bit_\w+|\w+_bit)'''))"
# the same for problem_minute / marker_minute, whose supervisor lines name the process in `subject`
NOT_BIT_PM = NOT_BIT + r" AND NOT coalesce(regexp_matches(subject, '^bit_|_bit$'), FALSE)"


class BadParam(ValueError):
    pass


# ----------------------------------------------------------------------------- helpers
def parse_ts(v) -> dt.datetime | None:
    if v in (None, ""):
        return None
    s = str(v).strip().replace("T", " ").rstrip("Z")
    try:
        return dt.datetime.fromisoformat(s)
    except ValueError:
        raise BadParam(f"not a date/time: {v!r} (use YYYY-MM-DD HH:MM[:SS])")


def parse_int(v, default=None, lo=None, hi=None) -> int | None:
    if v in (None, ""):
        return default
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise BadParam(f"not a number: {v!r}")
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


class Where:
    """Collects WHERE clauses and their bound arguments."""

    def __init__(self, skew_pad: dt.timedelta = dt.timedelta(hours=12), system=None):
        """`system`: a system number, or the query's params dict (its "system" is used). Every table
        has a system column, so every query is limited to the chosen system."""
        self.parts: list[str] = []
        self.args: list = []
        self.skew_pad = skew_pad
        if isinstance(system, dict):
            system = system.get("system")
        if system not in (None, ""):
            self.add("system = ?", str(system))

    def add(self, clause: str, *args):
        self.parts.append(clause)
        self.args.extend(args)
        return self

    def time(self, start, end, col="t", raw: str | None = "ts_utc"):
        """Range on the clock-corrected time `col`. `raw` (the uncorrected, sorted column) gets a
        padded copy of the range so DuckDB can skip row groups."""
        start, end = parse_ts(start), parse_ts(end)
        if start:
            if raw:
                self.add(f"{raw} >= ?", start - self.skew_pad)
            self.add(f"{col} >= ?", start)
        if end:
            if raw:
                self.add(f"{raw} <= ?", end + self.skew_pad)
            self.add(f"{col} <= ?", end)
        return self

    def eq(self, col, v):
        if v not in (None, ""):
            self.add(f"{col} = ?", v)
        return self

    def min_sev(self, v, col="sev"):
        if v not in (None, ""):
            if v not in SEV_RANK:
                raise BadParam(f"unknown severity {v!r}")
            self.add(f"sev_rank({col}) >= ?", SEV_RANK[v])
        return self

    def contains(self, col, v):
        if v not in (None, ""):
            self.add(f"{col} ILIKE ?", f"%{v}%")
        return self

    @property
    def sql(self):
        return ("WHERE " + "\n  AND ".join(self.parts)) if self.parts else ""


@dataclass
class Param:
    name: str
    label: str
    type: str = "text"          # text | int | datetime | layer | host | component | severity | choice | bool
    default: object = None
    required: bool = False
    help: str = ""
    choices: list | None = None


@dataclass
class CatalogQuery:
    id: str
    title: str
    category: str
    description: str
    params: list[Param]
    build: Callable[[dict, dt.timedelta], tuple[str, list]] = field(repr=False)
    chart: dict | None = None   # {"type": "bar"|"line", "x": col, "y": col, "series": col|None}

    def describe(self):
        d = asdict(self)
        d.pop("build")
        return d


# common parameter sets
FROM = Param("from", "From (UTC)", "datetime", help="Leave empty for the start of the data")
TO = Param("to", "To (UTC)", "datetime", help="Leave empty for the end of the data")
LAYER = Param("layer", "Layer", "layer", help="network = switches, edge = Ana/Int machines, backend = BE cluster")
HOST = Param("host", "Host", "host")
COMPONENT = Param("component", "Component", "component")


def sev_param(default="WARNING"):
    return Param("min_sev", "Minimum severity", "severity", default)


def limit_param(default=200, hi=5000):
    return Param("limit", "Max rows", "int", default, help=f"up to {hi}")


# ----------------------------------------------------------------------------- builders
def q_around_moment(p, pad):
    t0 = parse_ts(p.get("t0"))
    if not t0:
        raise BadParam("pick the moment to look around")
    m = parse_int(p.get("minutes"), 2, 0, 24 * 60)
    w = Where(pad, p).time(t0 - dt.timedelta(minutes=m), t0 + dt.timedelta(minutes=m))
    w.add("NOT is_echo").min_sev(p.get("min_sev")).eq("layer", p.get("layer"))
    return f"""SELECT t, layer, host, component, sev, left(message, 400) AS message
FROM ev
{w.sql}
ORDER BY t
LIMIT 3000""", w.args


def q_top_problems(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to")).add("NOT is_echo")
    if p.get("hide_noise", True) not in (False, "false", "0", ""):
        w.add("NOT noise")
    w.min_sev(p.get("min_sev") or "WARNING").eq("layer", p.get("layer")).eq("host", p.get("host"))
    w.eq("component", p.get("component"))
    return f"""SELECT layer, host, component, sev, msg_template(message) AS pattern,
       sum(coalesce(repeat_count, 1)) AS occurrences, min(t) AS first_seen, max(t) AS last_seen,
       any_value(left(message, 300)) AS example
FROM ev
{w.sql}
GROUP BY ALL
ORDER BY occurrences DESC
LIMIT ?""", w.args + [parse_int(p.get("limit"), 50, 1, 1000)]


def q_error_bursts(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="minute", raw=None)
    w.add("sev IN ('ERROR', 'CRITICAL')").eq("layer", p.get("layer")).eq("host", p.get("host"))
    factor = parse_int(p.get("factor"), 10, 2, 1000)
    min_n = parse_int(p.get("min_count"), 10, 1)
    return f"""WITH m AS (
    SELECT minute, layer, host, component, sum(n) AS errors
    FROM activity_minute
    {w.sql}
    GROUP BY ALL),
s AS (SELECT host, component, median(errors) AS usual_per_minute FROM m GROUP BY ALL)
SELECT m.minute, m.layer, m.host, m.component, m.errors, s.usual_per_minute,
       round(m.errors / greatest(s.usual_per_minute, 1), 1) AS times_usual
FROM m JOIN s USING (host, component)
WHERE m.errors >= ? * greatest(s.usual_per_minute, 1) AND m.errors >= ?
ORDER BY m.errors DESC
LIMIT 200""", w.args + [factor, min_n]


def q_component_log(p, pad):
    if not p.get("host") or not p.get("component"):
        raise BadParam("pick a host and a component")
    w = Where(pad, p).time(p.get("from"), p.get("to")).eq("host", p["host"]).eq("component", p["component"])
    w.add("NOT is_echo").min_sev(p.get("min_sev")).contains("message", p.get("text"))
    return f"""SELECT t, sev, logger, thread, left(message, 1000) AS message, file, line_no
FROM ev
{w.sql}
ORDER BY t
LIMIT ?""", w.args + [parse_int(p.get("limit"), 1000, 1, 10000)]


def q_search(p, pad):
    if not p.get("text"):
        raise BadParam("type some text to search for")
    w = Where(pad, p).time(p.get("from"), p.get("to")).add("NOT is_echo").contains("message", p["text"])
    w.eq("layer", p.get("layer")).eq("host", p.get("host")).eq("component", p.get("component"))
    w.min_sev(p.get("min_sev"))
    return f"""SELECT t, layer, host, component, sev, left(message, 600) AS message
FROM ev
{w.sql}
ORDER BY t
LIMIT ?""", w.args + [parse_int(p.get("limit"), 1000, 1, 10000)]


def q_silent(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="minute", raw=None)
    w.eq("layer", p.get("layer")).eq("host", p.get("host"))
    gap = parse_int(p.get("min_gap"), 15, 1)
    return f"""WITH m AS (
    SELECT DISTINCT layer, host, component, minute FROM activity_minute {w.sql}),
g AS (
    SELECT *, minute - lag(minute) OVER (PARTITION BY host, component ORDER BY minute) AS gap FROM m)
SELECT layer, host, component, minute - gap AS silent_from, minute AS back_at,
       round(epoch(gap) / 60) AS silent_minutes
FROM g
WHERE gap >= to_minutes(CAST(? AS BIGINT))
ORDER BY gap DESC
LIMIT 300""", w.args + [gap]


def q_restarts(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to")).eq("host", p.get("host"))
    w.add("component = 'supervisor' AND logger = 'supervisor'")
    w.add("""regexp_matches(message, '^(starting|restarting|stop |process ''.*'' stopped|.*cooldown|.*forcing kill|exited:|gave up:|spawned:)')""")
    return f"""SELECT t, host, sev, left(message, 300) AS message
FROM ev
{w.sql}
ORDER BY t
LIMIT 3000""", w.args


def q_switch_events(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to")).eq("host", p.get("host"))
    if p.get("hide_noise", True) not in (False, "false", "0", ""):
        w.add("NOT is_noise('switch', tag, 'junos', message)")
    return f"""WITH s AS (SELECT * FROM switch_log {w.sql})
SELECT date_trunc('minute', s.t) AS minute, s.host AS switch, s.tag, s.sev,
       any_value(left(s.message, 300)) AS switch_message, count(*) AS n,
       (SELECT count(*) FROM problems e
         WHERE e.layer = 'edge' AND e.system = s.system
           AND e.ts_utc BETWEEN date_trunc('minute', s.t) - INTERVAL 1 MINUTE AND date_trunc('minute', s.t) + INTERVAL 2 MINUTE
           AND date_trunc('minute', e.t) = date_trunc('minute', s.t)) AS edge_problems_same_minute
FROM s
GROUP BY ALL
ORDER BY minute
LIMIT 2000""", w.args


def q_chunk_gaps(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"))
    min_gap = parse_int(p.get("min_gap_s"), 10, 1)
    return f"""SELECT * FROM (
    SELECT source, component, prpcast_id, t, chunk_id,
           chunk_id - lag(chunk_id) OVER w AS chunk_step,
           round(epoch(t - lag(t) OVER w), 1) AS seconds_since_previous
    FROM chunk_events
    {w.sql}
    WINDOW w AS (PARTITION BY source, component, prpcast_id ORDER BY t))
WHERE chunk_step > 1 OR seconds_since_previous > ?
ORDER BY seconds_since_previous DESC
LIMIT 300""", w.args + [min_gap]


def q_k8s_warnings(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to")).add("type = 'WARNING'")
    return f"""SELECT reason, namespace,
       regexp_replace(object, '-[a-z0-9]{{5,10}}(-[a-z0-9]{{4,5}})?$', '') AS workload,
       count(*) AS n, min(t) AS first_seen, max(t) AS last_seen, any_value(message) AS example
FROM k8s_events
{w.sql}
GROUP BY ALL
ORDER BY n DESC""", w.args


def q_be_errors(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to")).add("layer = 'backend'").min_sev(p.get("min_sev") or "ERROR")
    if p.get("hide_noise", True) not in (False, "false", "0", ""):
        w.add("NOT noise")
    w.eq("tag", p.get("namespace"))
    return f"""SELECT tag AS namespace, component, sev, msg_template(message) AS pattern, count(*) AS n,
       min(t) AS first_seen, max(t) AS last_seen, any_value(left(message, 300)) AS example
FROM ev
{w.sql}
GROUP BY ALL
ORDER BY n DESC
LIMIT 100""", w.args


def q_layer_hourly(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="minute", raw=None).min_sev(p.get("min_sev") or "WARNING")
    if p.get("hide_noise", True) not in (False, "false", "0", ""):
        w.add("NOT noise")
    return f"""SELECT date_trunc('hour', minute) AS hour, layer, sum(n) AS problems
FROM activity_minute
{w.sql}
GROUP BY ALL
ORDER BY hour, layer""", w.args


def q_volume(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="minute", raw=None)
    w.eq("layer", p.get("layer")).eq("host", p.get("host"))
    return f"""SELECT layer, host, component, sum(n) AS events,
       sum(n) FILTER (sev = 'WARNING') AS warnings,
       sum(n) FILTER (sev IN ('ERROR', 'CRITICAL')) AS errors,
       min(minute) AS first_seen, max(minute) AS last_seen
FROM activity_minute
{w.sql}
GROUP BY ALL
ORDER BY layer, host, events DESC""", w.args


def q_alerts_hourly(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="alert_time", raw=None).add("alert_level IS NOT NULL")
    w.eq("alert_level", p.get("level"))
    return f"""SELECT date_trunc('hour', alert_time) AS hour, alert_level, count(*) AS alerts
FROM alerts
{w.sql}
GROUP BY ALL
ORDER BY hour, alert_level""", w.args


def q_alerts_list(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="alert_time", raw=None).add("alert_level IS NOT NULL")
    w.eq("alert_level", p.get("level"))
    return f"""SELECT alert_time, alert_level, class_id, root_class_id, round(distance_m) AS distance_m,
       round(score, 3) AS score, alert_id
FROM alerts
{w.sql}
ORDER BY alert_time
LIMIT 5000""", w.args


def q_windows(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="ts_utc", raw=None).eq("host", p.get("host"))
    lvl = p.get("level") or "Warning"
    levels = {"Critical": ["Critical"], "Error": ["Critical", "Error"],
              "Warning": ["Critical", "Error", "Warning"]}.get(lvl, ["Critical", "Error", "Warning"])
    w.add(f"level IN ({', '.join('?' * len(levels))})", *levels)
    return f"""SELECT ts_utc AS t, host, log_name, provider, event_id, level, left(message, 400) AS message
FROM win_events
{w.sql}
ORDER BY ts_utc
LIMIT 3000""", w.args


def q_http_errors(p, pad):
    w = Where(pad, p).time(p.get("from"), p.get("to"), col="ts_utc", raw=None)
    w.add("status >= ?", parse_int(p.get("min_status"), 400, 100, 599))
    return f"""SELECT host, method, regexp_replace(path, '\\?.*$', '') AS path, status, count(*) AS n,
       min(ts_utc) AS first_seen, max(ts_utc) AS last_seen
FROM http_access
{w.sql}
GROUP BY ALL
ORDER BY n DESC
LIMIT 200""", w.args


def q_clock(p, pad):
    w = Where(pad, p)
    return f"""SELECT host, role, skew_seconds, round(skew_seconds / 3600, 2) AS skew_hours, note
FROM host_clock {w.sql} ORDER BY role, host""", w.args


def q_inventory(p, pad):
    w = Where(pad, p)
    return f"""SELECT source, host, kind, count(*) AS files, round(sum(size) / 1e6, 1) AS mb,
       any_value(container) AS example_container
FROM source_files {w.sql} GROUP BY ALL ORDER BY source, mb DESC""", w.args


# ----------------------------------------------------------------------------- catalog
NOISE = Param("hide_noise", "Hide known noise", "bool", True,
              help="Switch PHCD_CULR messages and BE CoreDNS lookup timeouts (see is_noise in db/views.sql)")
SWITCH_NOISE = Param("hide_noise", "Hide PHCD_CULR noise", "bool", True,
                     help="Juniper PFE message that repeats every few seconds on every switch")

CATALOG: list[CatalogQuery] = [
    # --- investigate
    CatalogQuery("around_moment", "What happened around a moment?", "Investigate",
                 "Every event on all three layers in a window around one point in time, in time order.",
                 [Param("t0", "Moment (UTC)", "datetime", required=True),
                  Param("minutes", "± minutes", "int", 2), sev_param("WARNING"), LAYER],
                 q_around_moment),
    CatalogQuery("search", "Search log messages", "Investigate",
                 "Find log lines that contain some text (case-insensitive).",
                 [Param("text", "Text", "text", required=True), FROM, TO, LAYER, HOST, COMPONENT,
                  sev_param(""), limit_param(1000, 10000)],
                 q_search),
    CatalogQuery("component_log", "Log of one component", "Investigate",
                 "The log lines of a single component on a single host.",
                 [Param("host", "Host", "host", required=True), Param("component", "Component", "component", required=True),
                  FROM, TO, sev_param("INFO"), Param("text", "Containing text", "text"), limit_param(1000, 10000)],
                 q_component_log),
    CatalogQuery("top_problems", "Top recurring problems", "Investigate",
                 "Warnings and errors grouped by message shape (numbers and IDs masked), most frequent first.",
                 [FROM, TO, LAYER, HOST, COMPONENT, sev_param("WARNING"), limit_param(50, 1000), NOISE],
                 q_top_problems),
    CatalogQuery("error_bursts", "Error bursts", "Investigate",
                 "Minutes where a component logged many more errors than it usually does.",
                 [FROM, TO, LAYER, HOST, Param("factor", "× usual rate", "int", 10), Param("min_count", "At least N errors", "int", 10)],
                 q_error_bursts),
    CatalogQuery("silent", "Components that went silent", "Investigate",
                 "Periods where a component wrote no log lines at all (stopped, hung or lost logging).",
                 [FROM, TO, LAYER, HOST, Param("min_gap", "Silent for at least (minutes)", "int", 15)],
                 q_silent),
    CatalogQuery("layer_hourly", "Problems per layer per hour", "Overview",
                 "Warnings and errors per hour on each layer: a quick way to see when things went wrong.",
                 [FROM, TO, sev_param("WARNING"),
                  Param("hide_noise", "Hide known noise", "bool", True, help="CoreDNS internet lookups, switch PHCD messages")],
                 q_layer_hourly, chart={"type": "bar", "x": "hour", "y": "problems", "series": "layer"}),
    CatalogQuery("volume", "Log volume per component", "Overview",
                 "How much each component logged, with its warning and error counts.",
                 [FROM, TO, LAYER, HOST], q_volume),
    # --- edge
    CatalogQuery("restarts", "Process restarts (edge supervisor)", "Edge",
                 "Start, stop, crash and restart lines from the supervisor on the edge machines.",
                 [FROM, TO, HOST], q_restarts),
    CatalogQuery("chunk_gaps", "Gaps in the edge chunk stream", "Edge",
                 "Places where the chunk_id sequence jumps or no chunk arrived for a while.",
                 [FROM, TO, Param("min_gap_s", "Gap of at least (seconds)", "int", 10)], q_chunk_gaps),
    CatalogQuery("alerts_hourly", "Alerts per hour", "Edge",
                 "Pulse alerts per hour by alert level.",
                 [FROM, TO, Param("level", "Alert level", "choice", "", choices=["", "L1", "L2", "L3"])],
                 q_alerts_hourly, chart={"type": "bar", "x": "hour", "y": "alerts", "series": "alert_level"}),
    CatalogQuery("alerts_list", "Alert list", "Edge",
                 "Individual pulse alerts with class, distance and score.",
                 [FROM, TO, Param("level", "Alert level", "choice", "", choices=["", "L1", "L2", "L3"])], q_alerts_list),
    CatalogQuery("windows", "Windows event log problems", "Edge",
                 "Errors and warnings from the Windows event logs of the edge machines.",
                 [FROM, TO, HOST, Param("level", "Minimum level", "choice", "Warning", choices=["Warning", "Error", "Critical"])],
                 q_windows),
    CatalogQuery("http_errors", "HTTP errors (edge web servers)", "Edge",
                 "Failed HTTP requests from the access logs, grouped by path and status.",
                 [FROM, TO, Param("min_status", "Status at least", "int", 400)], q_http_errors),
    # --- network
    CatalogQuery("switch_events", "Switch events vs. edge problems", "Network",
                 "Switch syslog messages per minute, with how many edge problems happened in the same minute.",
                 [FROM, TO, HOST, SWITCH_NOISE], q_switch_events),
    # --- backend
    CatalogQuery("be_errors", "Backend errors by container", "Backend",
                 "Errors in the BE Kubernetes cluster, grouped by namespace, container and message shape.",
                 [FROM, TO, Param("namespace", "Namespace", "text"), sev_param("ERROR"),
                  Param("hide_noise", "Hide CoreDNS lookup timeouts", "bool", True)], q_be_errors),
    CatalogQuery("k8s_warnings", "Kubernetes warning events", "Backend",
                 "Failed probes, back-offs and kills reported by Kubernetes, grouped by workload.",
                 [FROM, TO], q_k8s_warnings),
    # --- data
    CatalogQuery("clock", "Clock corrections per host", "Data",
                 "How much each host's timestamps are shifted to line up with the others.", [], q_clock),
    CatalogQuery("inventory", "Loaded source files", "Data",
                 "Which log files and archives are in the database.", [], q_inventory),
]
BY_ID = {q.id: q for q in CATALOG}
