"""Critical events timeline + first root-cause analysis (RCA), following the pz-log-investigator method
(pz-edge-ai/.claude/agents/pz-log-investigator.md): anchor on hard breaks, categorize every line, then
Trigger -> Root cause -> Symptoms -> Consequence -> Recovery.

* timeline(): the errors (and warnings) between From and To in time order, one line per run of the same
  message on the same component (repeats closer than `gap` minutes collapse into "×N, first – last"), plus
  the supervisor's process stops / restarts (crash, crash loop, cold start), AMQP availability changes,
  recorder starts and switch reboots, each with its category (investigator.toml). Read from the
  problem_minute / marker_minute summaries.
* drill(): for one line, what happened upstream of that service from 15 min before to 5 min after it,
  each with its distance (hops) in the dependency graph (dependencies.toml), and an RCA: the trigger (the
  earliest new upstream event), the root cause (the strongest-evidence candidate: hard breaks, then causes,
  then errors), the symptoms, the consequence and the recovery (looked for up to an hour after the event),
  plus the other candidates ranked. A heuristic to start from, not a verdict.
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import threading
import tomllib
from collections import defaultdict, deque
from pathlib import Path

from catalog import NOT_BIT_PM, SEV_RANK, BadParam, parse_ts
import boots
import important

PATH = Path(__file__).with_name("dependencies.toml")
RULES = Path(__file__).with_name("investigator.toml")
_INGEST = Path(__file__).resolve().parents[1] / "db" / "ingest"
MAX_LINES = 400
TIMELINE_LAYERS = ("edge",)   # the range timeline covers the edge machines (the drill-in also looks upstream)
BASELINE_MIN = 60      # drill-in: a message already seen in this many minutes before the window is background
RECOVERY_MIN = 60      # drill-in: how far after the event to look for the recovery
_lock = threading.Lock()
_cfg: dict = {"mtime": None}
_rules: dict = {"mtime": None}


# ------------------------------------------------------------------ categories (investigator.toml)
# the categories this module sets itself (lifecycle, markers, silences); investigator.toml must define them
CODE_CATS = {"crash", "crash_loop", "cold_start", "reboot", "restart", "recorder", "recorder_loop",
             "amqp_down", "amqp_up", "silent", "hardware", "error"}


def rules() -> dict:
    """{match: [(id, component re | None, text re | None)], cats: {id: (label, role)}, weights: {role: int}}"""
    with _lock:
        m = RULES.stat().st_mtime
        if m != _rules["mtime"]:
            try:
                raw = tomllib.loads(RULES.read_text(encoding="utf-8"))
                cats, match = {}, []
                for c in raw.get("category", []):
                    cats.setdefault(c["id"], (c.get("label", c["id"]), c["role"]))
                    if c.get("component") or c.get("text"):
                        match.append((c["id"], re.compile(c["component"], re.I) if c.get("component") else None,
                                      re.compile(c["text"], re.I) if c.get("text") else None))
                weights = {k: int(v) for k, v in raw.get("roles", {}).items()}
                if bad := {role for _, role in cats.values()} - set(weights):
                    raise KeyError(f"role(s) {', '.join(sorted(bad))} have no weight in [roles]")
                if missing := CODE_CATS - set(cats):
                    raise KeyError(f"category id(s) {', '.join(sorted(missing))} are not defined")
            except (tomllib.TOMLDecodeError, KeyError, re.error, TypeError, ValueError) as e:
                raise BadParam(f"{RULES.name}: {e}") from None
            _rules.update(mtime=m, match=match, cats=cats, weights=weights)
        return {"match": _rules["match"], "cats": _rules["cats"], "weights": _rules["weights"]}


def classify(lines: list[dict]):
    """Sets each line's cat, cat_label and role: the category this module gave it, else the first matching
    rule, else 'error'."""
    r = rules()
    for x in lines:
        if x.get("cat") not in r["cats"]:
            text = "\n".join(filter(None, [x.get("text"), x.get("example")]))
            comp = x.get("component") or ""
            x["cat"] = next((cid for cid, c, t in r["match"]
                             if (c is None or c.search(comp)) and (t is None or t.search(text))), "error")
        x["cat_label"], x["role"] = r["cats"][x["cat"]]


def local_tz() -> str:
    """The edge machines' wall-clock zone: the same one the loader used to turn their local times into UTC."""
    if str(_INGEST) not in sys.path:
        sys.path.insert(0, str(_INGEST))
    import parsers   # db/ingest/parsers.py: stdlib only
    return parsers.EDGE_TZ


# UTC hour -> offset of the edge zone. DuckDB converts (as the loader does): zoneinfo can't be used here,
# backend/sysconfig.py shadows the stdlib module it needs, and Windows has no zone database of its own.
_offsets: dict[dt.datetime, dt.timedelta] = {}


def _prime_tz(db, start: dt.datetime, end: dt.datetime):
    lo = (start - dt.timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    hi = end + dt.timedelta(days=1)
    if lo in _offsets and hi.replace(minute=0, second=0, microsecond=0) in _offsets:
        return
    rows = db.records(f"""SELECT h, epoch(timezone('{local_tz()}', timezone('UTC', h))) - epoch(h) AS off
                          FROM range(CAST(? AS TIMESTAMP), CAST(? AS TIMESTAMP), INTERVAL 1 HOUR) t(h)""", [lo, hi])
    with _lock:
        for r in rows:
            _offsets[_ts(r["h"])] = dt.timedelta(seconds=float(r["off"]))


def _local_day(t: dt.datetime) -> dt.date:
    """The edge-local date of a UTC time (after _prime_tz for its range)."""
    return (t + _offsets.get(t.replace(minute=0, second=0, microsecond=0), dt.timedelta(0))).date()


# ------------------------------------------------------------------ dependency graph
def graph() -> dict:
    """{machines: {id: {name, hosts|None, layer, shared}}, services: {id: {machine, name, match, needs}}}"""
    with _lock:
        m = PATH.stat().st_mtime
        if m != _cfg["mtime"]:
            try:
                raw = tomllib.loads(PATH.read_text(encoding="utf-8"))
                machines = {k: {"name": v.get("name", k), "layer": v.get("layer", "edge"),
                                "hosts": re.compile(v["hosts"], re.I) if v.get("hosts") else None,
                                "shared": list(v.get("shared", []))}
                            for k, v in raw.get("machine", {}).items()}
                services = {}
                for s in raw.get("service", []):
                    mid, _, name = s["id"].partition(".")
                    if mid not in machines:
                        raise BadParam(f"service {s['id']}: unknown machine {mid!r}")
                    services[s["id"]] = {"machine": mid, "name": name, "match": re.compile(s["match"], re.I),
                                         "needs": [(n["on"], n.get("via", "")) for n in s.get("needs", [])]}
                for sid, s in services.items():
                    for on, _ in s["needs"]:
                        if on not in services:
                            raise BadParam(f"service {sid}: needs unknown service {on!r}")
                for k, mc in machines.items():
                    for on in mc["shared"]:
                        if on not in services:
                            raise BadParam(f"machine {k}: shared service {on!r} is not defined")
            except (tomllib.TOMLDecodeError, KeyError, re.error, TypeError) as e:
                raise BadParam(f"{PATH.name}: {e}") from None
            _cfg.update(mtime=m, machines=machines, services=services)
        return {"machines": _cfg["machines"], "services": _cfg["services"]}


def machine_of(layer: str, host: str) -> str | None:
    for mid, mc in graph()["machines"].items():
        if mc["layer"] == "network" and layer == "network":
            return mid
        if mc["hosts"] is not None and layer != "network" and mc["hosts"].search(host or ""):
            return mid
    return None


def service_of(layer: str, host: str, name: str | None) -> str | None:
    """The service id of a component (or of a supervised process name), or None."""
    mid = machine_of(layer, host)
    if mid is None or not name:
        return None
    for sid, s in graph()["services"].items():
        if s["machine"] == mid and s["match"].search(name):
            return sid
    return None


def label(sid: str | None) -> str:
    if not sid:
        return ""
    g = graph()
    s = g["services"][sid]
    mc = g["machines"][s["machine"]]
    return mc["name"] if mc["layer"] == "network" else f"{mc['name']} {s['name']}"


def present(db, system) -> set[str]:
    """The services this system really has (it logged something), so the chain skips paths it doesn't use
    (e.g. the AMQP forwarder_analyser path when the data goes over the UDP diode)."""
    rows = db.query("SELECT DISTINCT layer, host, component FROM activity_minute WHERE system = ?", [system])["rows"]
    out = {service_of(l, h, c) for l, h, c in rows}
    subj = db.query("""SELECT DISTINCT layer, host, subject FROM problem_minute
                       WHERE system = ? AND kind = 'lifecycle' AND subject IS NOT NULL""", [system])["rows"]
    out |= {service_of(l, h, c) for l, h, c in subj}
    out.discard(None)
    return out


def upstream(sid: str, have: set[str] | None = None) -> dict[str, dict]:
    """{service: {hops, via, child}} for the service and everything it depends on (breadth first: the
    shortest path wins), plus each involved machine's shared services (broker, supervisor). With `have`,
    services the system doesn't run are left out (and not walked through)."""
    g = graph()
    out = {sid: {"hops": 0, "via": "", "child": None}}
    todo = deque([sid])
    while todo:
        cur = todo.popleft()
        h = out[cur]["hops"]
        needs = list(g["services"][cur]["needs"])
        needs += [(x, "same machine (broker / supervisor)") for x in g["machines"][g["services"][cur]["machine"]]["shared"]]
        for on, via in needs:
            if on not in out and (have is None or on in have):
                out[on] = {"hops": h + 1, "via": via, "child": cur}
                todo.append(on)
    return out


# ------------------------------------------------------------------ helpers
def _first(s) -> str:
    """First line of a message ('' for none)."""
    return (s or "").split("\n", 1)[0]


def _ts(v) -> dt.datetime | None:
    return parse_ts(v) if v is not None else None


def _filters(system, start, end, min_sev, hide_noise, no_bit, imp_sql, layers) -> tuple[str, list]:
    """WHERE clause + args for problem_minute in [start, end] (lifecycle lines count whatever their severity)."""
    parts = ["system = ?", "minute >= date_trunc('minute', CAST(? AS TIMESTAMP))", "minute <= ?",
             "(kind = 'lifecycle' OR sev_rank(sev) >= ?)"]
    args = [system, start, end, SEV_RANK[min_sev]]
    if hide_noise:
        parts.append("NOT noise")
    if no_bit:
        parts.append(NOT_BIT_PM)
    if imp_sql:
        parts.append(imp_sql)
    parts.append(f"layer IN ({', '.join('?' * len(layers))})")
    args += list(layers)
    return " AND ".join(parts), args


_TELLING = re.compile(r"exception|error|fail|can'?t|cannot|timed? ?out|refused|lost|missed|crash|denied", re.I)
_EXIT = re.compile(r"exitCode (-?\d+)")
_REASON = re.compile(r"^stop \S+: (.+)$")


def _lifecycle_line(rows: list[dict]) -> dict:
    """One line for a cluster of supervisor lines about one process (stop reason, exit, restart, ...)."""
    stopped = restarts = starts = cooldown = keepalive = 0
    exits, reasons = set(), set()
    for r in rows:
        ex, n = r["example"] or "", r["n"]
        if ex.startswith("process '"):
            stopped += n
            if m := _EXIT.search(ex):
                exits.add(m[1])
        elif ex.startswith("stop "):
            if m := _REASON.match(_first(ex)):
                reasons.add(m[1])
        elif ex.startswith("restarting "):
            restarts += n
        elif ex.startswith("starting "):
            starts += n
        elif "held in cooldown" in ex:
            cooldown += n
        elif ex.startswith("keep alive failure"):
            keepalive += n
    bits = []
    if keepalive:
        bits.append(f"keep-alive lost ×{keepalive}" if keepalive > 1 else "keep-alive lost")
    if stopped:
        bits.append(("stopped" + (f" ×{stopped}" if stopped > 1 else "")) +
                    (f" (exitCode {', '.join(sorted(exits))})" if exits else ""))
    if reasons:
        bits.append("reason: " + ", ".join(sorted(reasons)))
    if restarts:
        bits.append("restarted" + (f" ×{restarts}" if restarts > 1 else ""))
    if starts:
        bits.append("started" + (f" ×{starts}" if starts > 1 else ""))
    if cooldown:
        bits.append("held in cooldown")
    # a crash: stopped with no stop request; exitCode 0 after "stop X: <reason>" was asked for
    crash = stopped and not reasons and any(e != "0" for e in exits)
    first = rows[0]
    t0, t1 = min(r["t0"] for r in rows), max(r["t1"] for r in rows)
    # investigator: exitCode repeating for one process, > 3 within an hour = unstable (crash loop)
    loop = crash and stopped >= 3 and stopped / max(1.0, (t1 - t0).total_seconds() / 3600) >= 3
    if loop:
        bits.insert(0, "crash loop")
    if not first["subject"]:                 # a helper with no name in its command (e.g. "timeout 99999")
        cmd = re.sub(r"^(re)?starting |\s+\d+ time$", "", _first(first["example"]))[:60]
        bits.append(f"supervisor child '{cmd}'")
    return {"t0": t0, "t1": t1, "n": sum(r["n"] for r in rows),
            "layer": first["layer"], "host": first["host"], "component": first["subject"] or "supervisor",
            "sev": "ERROR" if crash or keepalive else "WARNING" if stopped else "INFO",
            "kind": "lifecycle", "cat": "crash_loop" if loop else "crash" if crash or keepalive else "restart",
            "text": " · ".join(bits) or (first["example"] or "")[:200],
            "example": "\n".join(sorted({_first(r["example"])[:200] for r in rows}))}


COLD_START_PROCS = 5     # this many processes started on one machine within COLD_START_SEC = a cold start
COLD_START_SEC = 60


def _cold_starts(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Investigator Phase 2: the moment (almost) every child process of a machine's supervisor starts within
    seconds of each other is a cold boot (or a supervisor restart). Returns (cold start lines, the rows left)."""
    starts = defaultdict(list)
    for r in rows:
        if (r["example"] or "").startswith("starting "):
            starts[r["host"]].append(r)
    out, used = [], set()
    for host, rs in starts.items():
        rs.sort(key=lambda r: r["t0"])
        i = 0
        while i < len(rs):
            j = i
            while j + 1 < len(rs) and rs[j + 1]["t0"] - rs[i]["t0"] <= dt.timedelta(seconds=COLD_START_SEC):
                j += 1
            grp = rs[i:j + 1]
            procs = sorted({r["subject"] for r in grp if r["subject"]})
            if len(procs) >= COLD_START_PROCS:
                used |= {id(r) for r in grp}
                out.append({"t0": grp[0]["t0"], "t1": max(r["t1"] for r in grp), "n": len(procs),
                            "layer": grp[0]["layer"], "host": host, "component": "supervisor", "sev": "ERROR",
                            "kind": "lifecycle", "cat": "cold_start",
                            "text": f"cold start: {len(procs)} processes started within {COLD_START_SEC} s "
                                    f"(machine reboot or supervisor restart)",
                            "example": ", ".join(procs)})
                i = j + 1
            else:
                i += 1
    return out, [r for r in rows if id(r) not in used]


def _cluster_lifecycle(rows: list[dict], gap: dt.timedelta) -> list[dict]:
    for r in rows:
        r["t0"], r["t1"] = _ts(r["t0"]), _ts(r["t1"])
    out, rows = _cold_starts(rows)
    by = defaultdict(list)
    for r in rows:
        by[(r["host"], r["subject"] or "?")].append(r)
    for rs in by.values():
        rs.sort(key=lambda r: r["t0"])
        cur = [rs[0]]
        for r in rs[1:]:
            if r["t0"] - max(x["t1"] for x in cur) > gap:
                out.append(_lifecycle_line(cur))
                cur = []
            cur.append(r)
        out.append(_lifecycle_line(cur))
    return out


def _reboots(db, system, start, end, layers) -> list[dict]:
    if "network" not in layers:
        return []
    out = []
    for sw in boots.per_switch(db, system):
        for b in sw["boots"]:
            t = _ts(b["t"]) or _ts(b["requested_at"])
            if t is None or not (start <= t <= end):
                continue
            why = b["reason"] or (b["requested"] or "")[:120] or ", ".join(b["how"])
            out.append({"t0": t, "t1": t, "n": 1, "layer": "network", "host": sw["host"], "component": "junos",
                        "sev": "ERROR", "kind": "reboot", "cat": "reboot",
                        "text": f"switch rebooted{': ' + why if why else ''}",
                        "example": why})
    return out


def _ongoing(mins_in_window: int, mins_before: int, window_min: int) -> bool:
    """Background, not new: seen in 3+ minutes of the BASELINE_MIN before the window, and not at a clearly
    higher per-minute rate in the window than before it."""
    return mins_before >= 3 and mins_in_window / window_min <= 3 * mins_before / BASELINE_MIN


def _marker_rows(db, system, start, end, where_extra="") -> list[dict]:
    if not db.has_table("marker_minute"):          # older database: added on the next server start
        return []
    return [dict(r, t0=_ts(r["t0"]), t1=_ts(r["t1"])) for r in db.records(f"""
        SELECT * FROM marker_minute WHERE system = ? AND minute >= date_trunc('minute', CAST(? AS TIMESTAMP))
          AND minute <= ? {where_extra} ORDER BY t0""", [system, start, end])]


def _markers(rows: list[dict], gap: dt.timedelta, day_firsts: dict | None = None) -> list[dict]:
    """Lines from marker_minute rows: per host, runs of AMQP availability changes ("DOWN ×a / UP ×b, max
    retries:N"; the first DOWN of the machine's local day flagged), "Smart Recorder Start" (2+ within 10 min =
    recorder restart loop), and laser-receiver serial errors (with their recurrence count that day).
    `day_firsts`: {(host, local day): first amqp_down time} for the flag (computed from the whole day)."""
    out = []
    groups = defaultdict(list)
    for r in rows:
        fam = "amqp" if r["subject"] in ("amqp_down", "amqp_up") else r["subject"]
        groups[(r["host"], r["component"], fam)].append(r)
    for (host, comp, fam), rs in groups.items():
        rs.sort(key=lambda r: r["t0"])
        runs, cur = [], [rs[0]]
        for r in rs[1:]:
            if r["t0"] - max(x["t1"] for x in cur) > (gap if fam == "amqp" else dt.timedelta(minutes=10)):
                runs.append(cur)
                cur = []
            cur.append(r)
        runs.append(cur)
        for run in runs:
            t0, t1 = run[0]["t0"], max(r["t1"] for r in run)
            base = {"t0": t0, "t1": t1, "layer": run[0]["layer"], "host": host, "component": comp, "kind": "marker",
                    "subject": fam, "tpl": run[0]["tpl"], "example": run[0]["example"]}
            if fam == "amqp":
                down = sum(r["n"] for r in run if r["subject"] == "amqp_down")
                up = sum(r["n"] for r in run if r["subject"] == "amqp_up")
                retries = max((r["retries"] or 0 for r in run), default=0)
                first_down = min((r["t0"] for r in run if r["subject"] == "amqp_down"), default=None)
                first_of_day = bool(first_down and day_firsts and
                                    day_firsts.get((host, _local_day(first_down))) == first_down)
                bits = [f"DOWN ×{down}" if down > 1 else "DOWN" if down else "",
                        f"UP ×{up}" if up > 1 else "UP" if up else "",
                        f"max retries:{retries}" if retries else ""]
                text = "AMQP availability " + " / ".join(b for b in bits if b)
                if first_of_day:
                    text += " · first DOWN of the day"
                out.append(dict(base, n=down + up, cat="amqp_down" if down else "amqp_up", first_of_day=first_of_day,
                                sev="ERROR" if first_of_day else "WARNING" if down else "INFO", text=text))
            elif fam == "recorder_start":
                n = sum(r["n"] for r in run)
                out.append(dict(base, n=n, cat="recorder_loop" if n >= 2 else "recorder",
                                sev="ERROR" if n >= 2 else "INFO",
                                text=f"recorder restart loop: Smart Recorder Start ×{n}" if n >= 2
                                else "Smart Recorder Start: the recorder (re)entered recording"))
            else:   # lr_comm
                n = sum(r["n"] for r in run)
                out.append(dict(base, n=n, cat="hardware", sev="WARNING",
                                text="laser receiver: LR COMMUNICATION ERROR" + (f" ×{n}" if n > 1 else "")))
    return out


def _amqp_day_firsts(rows: list[dict]) -> dict:
    """{(host, local day): first 'AMQP availability DOWN' of that day}, from marker rows that start at least a
    day before the range (see the callers of _marker_rows)."""
    firsts = {}
    for r in rows:
        if r["subject"] != "amqp_down":
            continue
        k = (r["host"], _local_day(r["t0"]))
        if k not in firsts or r["t0"] < firsts[k]:
            firsts[k] = r["t0"]
    return firsts


def _recurrences(lines: list[dict]):
    """Investigator: recurrences matter more than first occurrences. Hardware lines get their number within
    the machine's local day ("3rd time that day"), counted from the lines given (the range shown)."""
    seen = defaultdict(int)
    for x in sorted(lines, key=lambda x: x["t0"]):
        if x.get("cat") == "hardware":
            k = (x["host"], _first(x.get("tpl") or x.get("text")), _local_day(x["t0"]))
            seen[k] += 1
            if seen[k] > 1:
                n = seen[k]
                x["text"] += f" · {n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')} time that day"


def _merge_bursts(lines: list[dict]) -> list[dict]:
    """One multi-line report (RabbitMQ / Erlang crash reports, C++ exception dumps) is stored one event per
    line, each its own message shape: lines of one component with the same severity that start in the
    same second become one line, shown with its most telling text."""
    groups: dict = {}
    for x in lines:
        if x["kind"] != "problem":
            groups[id(x)] = [x]
            continue
        k = (x["host"], x["component"], x["sev"], x["t0"].replace(microsecond=0))
        groups.setdefault(k, []).append(x)
    out = []
    for g in groups.values():
        if len(g) == 1:
            out.append(g[0])
            continue
        def score(x):          # a real sentence beats an indented Erlang term / a bare line
            t = _first(x.get("example"))
            return (not t[:1].isspace() and len(t.strip()) > 15, bool(_TELLING.search(t)),
                    any(c.isalpha() for c in t[:20]), x["n"], -len(t))
        best = max(g, key=score)
        out.append(dict(best, t0=min(x["t0"] for x in g), t1=max(x["t1"] for x in g), n=max(x["n"] for x in g),
                        parts=len(g), tpls=[x.get("tpl") for x in g],
                        ongoing=all(x.get("ongoing", False) for x in g), text=_first(best["example"])[:240],
                        example="\n".join(_first(x["example"])[:200] for x in [best] + [y for y in g if y is not best][:39])))
    return out


def _decorate(lines):
    for x in lines:
        x["service"] = service_of(x["layer"], x["host"], x["component"])
        x["service_label"] = label(x["service"])
        if "text" not in x:
            x["text"] = _first(x["example"])[:240] if x.get("example") else ""
    classify(lines)
    _recurrences(lines)
    return lines


# ------------------------------------------------------------------ range timeline
MACHINE_WIDE = {"cold_start", "amqp_down", "amqp_up"}   # important wherever they are logged (the supervisor)


def _important(x, sel=important.NO_SEL) -> bool:
    """A line of a shown edge service (the user's "Hide noise" list, default important_services.toml; a restart
    line is matched on the process name it is about), or a machine-wide hard break."""
    return x.get("cat") in MACHINE_WIDE or (x["layer"] == "edge" and important.is_important(x["host"], x["component"], sel))


def timeline(db, system, start, end, *, min_sev="ERROR", hide_noise=True, no_bit=False, imp_sql=None,
             layers=("network", "edge", "backend"), sel=important.NO_SEL) -> dict:
    """Each line carries `important` (see _important): the UI lists those first. With imp_sql ("Important
    logs only"), only they are returned; the SQL filter is applied to the problem lines only, since restart
    lines and markers are logged by the supervisor and are matched on what they are about instead."""
    _prime_tz(db, start, end)
    minutes = max(1.0, (end - start).total_seconds() / 60)
    gap = min(120, max(10, round(minutes / 150)))          # 1 day -> 10 min, 8 days -> ~77 min, at most 2 h
    where, wargs = _filters(system, start, end, min_sev, hide_noise, no_bit, None, layers)
    probs = db.records(f"""
        WITH m AS (SELECT * FROM problem_minute WHERE {where} AND kind = 'problem'{f" AND ({imp_sql})" if imp_sql else ""}),
        g AS (SELECT *, CASE WHEN lag(minute) OVER w IS NULL OR minute - lag(minute) OVER w > to_minutes(CAST(? AS BIGINT))
                             THEN 1 ELSE 0 END AS brk
              FROM m WINDOW w AS (PARTITION BY layer, host, component, sev, tpl ORDER BY minute)),
        r AS (SELECT *, sum(brk) OVER (PARTITION BY layer, host, component, sev, tpl ORDER BY minute) AS run FROM g)
        SELECT min(t0) AS t0, max(t1) AS t1, sum(n) AS n, layer, host, component, sev, 'problem' AS kind, tpl,
               arg_min(example, t0) AS example
        FROM r GROUP BY layer, host, component, sev, tpl, run""", wargs + [gap])
    life = db.records(f"SELECT * FROM problem_minute WHERE {where} AND kind = 'lifecycle' ORDER BY t0", wargs)
    lines = _merge_bursts([dict(p, t0=_ts(p["t0"]), t1=_ts(p["t1"])) for p in probs])
    lines += _cluster_lifecycle(life, dt.timedelta(minutes=gap))
    lines += _reboots(db, system, start, end, layers)
    if "edge" in layers:
        # from a day before: the first AMQP DOWN of each local day is flagged
        marks = _marker_rows(db, system, start - dt.timedelta(days=1), end)
        lines += _markers([r for r in marks if r["t1"] >= start], dt.timedelta(minutes=gap), _amqp_day_firsts(marks))
    lines = _decorate(lines)
    for x in lines:
        x["important"] = _important(x, sel)
    if imp_sql:
        lines = [x for x in lines if x["important"]]
    total = len(lines)
    if total > MAX_LINES:    # keep important services first, then hard breaks, restarts / markers, the most severe and frequent
        w = rules()["weights"]
        rank = lambda x: (x["important"], w.get(x["role"], 0), x["kind"] != "problem", SEV_RANK.get(x["sev"], 0), x["n"])  # noqa: E731
        lines = sorted(lines, key=rank, reverse=True)[:MAX_LINES]
    lines.sort(key=lambda x: (x["t0"], -SEV_RANK.get(x["sev"], 0)))
    return {"gap_minutes": gap, "total": total, "lines": lines, "tz": local_tz()}


# ------------------------------------------------------------------ drill-in
def drill(db, system, layer, host, component, at: dt.datetime, *, kind="problem", tpl=None, before=15, after=5,
          hide_noise=True, no_bit=False, layers=("network", "edge", "backend")) -> dict:
    """`component`, `kind` and `tpl` (message shape) identify the clicked line; `at` is its first time."""
    g = graph()
    start, end = at - dt.timedelta(minutes=before), at + dt.timedelta(minutes=after)
    _prime_tz(db, start, end)
    anchor = service_of(layer, host, component)
    res = {"from": start, "to": end, "at": at, "anchor": anchor, "anchor_label": label(anchor) or f"{host} {component}",
           "lines": [], "note": None, "tz": local_tz()}
    if anchor is None:
        res["note"] = (f"{component} on {host} is not in the dependency map ({PATH.name}), so only its own "
                       f"events are shown. Backend (BE) services are not mapped.")
        nodes = {}
    else:
        nodes = upstream(anchor, present(db, system) | {anchor})
    res["chain"] = [{"service": s, "label": label(s), "hops": v["hops"], "via": v["via"], "child": label(v["child"])}
                    for s, v in sorted(nodes.items(), key=lambda kv: kv[1]["hops"])]

    def node_of(lay, h, comp):
        if anchor is None:
            return "self" if (h == host and comp == component) else None
        s = service_of(lay, h, comp)
        return s if s in nodes else None

    where, wargs = _filters(system, start, end, "WARNING", hide_noise, no_bit, None, layers)
    rows = db.records(f"""
        SELECT layer, host, component, sev, kind, subject, tpl, min(t0) AS t0, max(t1) AS t1, sum(n) AS n,
               count(DISTINCT minute) AS mins, arg_min(example, t0) AS example
        FROM problem_minute WHERE {where} AND t1 >= ? AND t0 <= ?
        GROUP BY ALL""", wargs + [start, end])
    # background: the same message in the hour before the window, at a similar rate (chronic, not new)
    base_from = start - dt.timedelta(minutes=BASELINE_MIN)
    # keyed on the first line of the shape: a message with / without a traceback after it is the same message
    prior = {(r["host"], r["component"], r["tpl1"]): r["mins"] for r in db.records(f"""
        SELECT host, component, split_part(tpl, chr(10), 1) AS tpl1, count(DISTINCT minute) AS mins FROM problem_minute
        WHERE system = ? AND kind = 'problem' AND minute >= ? AND minute < date_trunc('minute', CAST(? AS TIMESTAMP))
        GROUP BY ALL""", [system, base_from, start])}
    # restarts of other services on the same machines: not upstream, but often the trigger (a client
    # restarting shows up as broker errors), so they are listed too, never as the root cause
    machines = {machine_of(layer, host)} | {g["services"][s]["machine"] for s in nodes}
    lines, life = [], []
    for r in rows:
        if r["kind"] == "lifecycle":
            if node_of(r["layer"], r["host"], r["subject"] or "") or machine_of(r["layer"], r["host"]) in machines:
                life.append(r)
            continue
        if node_of(r["layer"], r["host"], r["component"]):
            ongoing = _ongoing(r["mins"], prior.get((r["host"], r["component"], _first(r["tpl"])), 0), before + after)
            lines.append(dict(r, t0=_ts(r["t0"]), t1=_ts(r["t1"]), ongoing=ongoing))
    lines = _merge_bursts(lines)
    lines += _cluster_lifecycle(life, dt.timedelta(minutes=2))
    if anchor is None or "network.switches" in nodes:
        lines += [x for x in _reboots(db, system, start, end, layers) if node_of("network", x["host"], "junos")]
    lines += _silences(db, system, start, end, at, node_of)
    # AMQP availability / recorder starts / laser-receiver errors on the chain or the same machines;
    # background when the same marker was there in 3+ minutes of the hour before at a similar rate
    # one query for all of it: a day before (first DOWN of the day), the hour before (background), the
    # window, and the hour after the event (recovery)
    marks = _marker_rows(db, system, start - dt.timedelta(days=1), at + dt.timedelta(minutes=RECOVERY_MIN))
    mprior, mmins = defaultdict(set), defaultdict(list)
    for r in marks:
        if base_from <= r["t0"] < start:
            mprior[(r["host"], r["component"], "amqp" if r["subject"].startswith("amqp") else r["subject"])].add(r["minute"])
    mrows = [r for r in marks if r["t1"] >= start and r["t0"] <= end
             and (node_of(r["layer"], r["host"], r["component"]) or machine_of(r["layer"], r["host"]) in machines)]
    for r in mrows:
        mmins[(r["host"], r["component"])].append((r["t0"], r["minute"]))
    for m in _markers(mrows, dt.timedelta(minutes=2), _amqp_day_firsts(marks)):
        mins = len({mi for t0, mi in mmins[(m["host"], m["component"])] if m["t0"] <= t0 <= m["t1"]})
        m["ongoing"] = (not m.get("first_of_day")
                        and _ongoing(mins, len(mprior[(m["host"], m["component"], m["subject"])]), before + after))
        lines.append(m)

    for x in lines:
        s = node_of(x["layer"], x["host"], x["component"]) if x["kind"] != "silent" else x["service"]
        related = s is None                       # a restart on the same machine, outside the chain
        if related:
            s = service_of(x["layer"], x["host"], x["component"])
        x["service"] = None if s == "self" else s
        info = nodes.get(s) if s and s != "self" and not related else None
        x["hops"] = None if related else info["hops"] if info else 0
        x["via"] = "same machine, not upstream" if related else info["via"] if info else ""
        x["service_label"] = label(x["service"]) or f"{x['host']} {x['component']}"
        x.setdefault("text", _first(x.get("example"))[:240])
        x.setdefault("ongoing", False)
        x["is_anchor_event"] = (x["host"] == host and x["component"] == component and x["kind"] == kind
                                and (kind != "problem" or not tpl or tpl in (x.get("tpls") or [x.get("tpl")])))
    classify(lines)
    _recurrences(lines)
    lines.sort(key=lambda x: (x["t0"], -(x["hops"] or 0)))
    res["lines"] = lines[:MAX_LINES]
    rca = res["rca"] = _rca(db, system, lines, at, host, component, marks)
    root = rca.pop("root")
    if root:
        root["is_root"] = True
    elif anchor is not None:
        chronic = any((x["hops"] or 0) > 0 and x["ongoing"] for x in lines)
        res["note"] = (f"Nothing new upstream of {label(anchor)} (no error, warning, restart, AMQP change or silence "
                       f"that wasn't already there in the hour before) up to this event"
                       + (" - only the background messages listed at the bottom" if chronic else "") +
                       f". The problem most likely starts in {label(anchor)} itself, or in something the logs "
                       f"don't show (the Windows Event Log is not loaded: a power loss or reboot shows only as a "
                       f"cold start).")
    return res


def _brief(x: dict) -> dict:
    """What the RCA box shows of a line."""
    return {"t": x["t0"], "label": x["service_label"], "text": x["text"], "cat_label": x.get("cat_label"),
            "role": x.get("role"), "hops": x.get("hops")}


def _rca(db, system, lines, at, host, component, marks) -> dict:
    """The investigator's Phase 4 for one event:
    * trigger: the first new observable on the chain (or a hard break on the same machine) before the event
    * root cause: the candidate with the strongest evidence (role weight: cause > hard break > error > stress),
      the earliest on a tie; symptoms (BIT, Telegraf, silences), recovery markers and noise never count,
      config debt only when there is nothing else (it 'screams all day' and is rarely the incident)
    * symptoms: the other new events after the trigger; consequence: services that went quiet and the event
    * recovery: the first sign the chain came back, up to RECOVERY_MIN after the event
    * candidates: the other plausible causes, ranked by evidence (investigator: list them, don't pick one
      arbitrarily); unexplained: symptoms upstream of the root cause, which it can't explain"""
    slack = at + dt.timedelta(seconds=30)
    w = rules()["weights"]
    new = [x for x in lines if not x["ongoing"] and x["role"] != "noise"]

    def eligible(x):
        if x["t0"] > slack or x["role"] in ("symptom", "recovery", "noise"):
            return False
        if (x["hops"] or 0) > 0:
            return True
        return x["hops"] is None and x["role"] == "hard_break"     # e.g. a cold start of the same machine

    cands = [x for x in new if eligible(x)]
    real = [x for x in cands if x["role"] != "config_debt"] or cands
    best = {}                       # one candidate per service + category: the earliest of each
    for x in sorted(real, key=lambda x: x["t0"]):
        best.setdefault((x["service"] or f"{x['host']} {x['component']}", x["cat"]), x)
    ranked = sorted(best.values(), key=lambda x: (-w.get(x["role"], 0), x["t0"], -(x["hops"] or 0)))
    trigger = min(real, key=lambda x: (x["t0"], -(x["hops"] or 0))) if real else None
    root = ranked[0] if ranked else None
    weak = bool(root) and w.get(root["role"], 0) < w["error"] and SEV_RANK.get(root["sev"], 0) < SEV_RANK["ERROR"]
    t_start = trigger["t0"] if trigger else at - dt.timedelta(minutes=5)
    symptoms = [x for x in new if x is not root and x is not trigger and not x["is_anchor_event"]
                and x["t0"] >= t_start and x["kind"] != "silent"
                and (x["role"] in ("symptom", "stress", "error", "operational") or (x["hops"] or 0) == 0)]
    consequence = [x for x in lines if x["kind"] == "silent"] + [x for x in lines if x["is_anchor_event"]][:1]
    # does the root cause explain every symptom? A symptom further upstream than the root can't be its effect
    unexplained = [x for x in symptoms if root and root["hops"] is not None and (x["hops"] or 0) > root["hops"]]
    return {"trigger": _brief(trigger) if trigger else None,
            "root": root, "root_brief": _brief(root) if root else None, "weak": weak,
            "same_as_trigger": root is trigger,
            "symptoms": [_brief(x) for x in symptoms[:8]], "more_symptoms": max(0, len(symptoms) - 8),
            "consequence": [_brief(x) for x in consequence],
            "recovery": _recovery(db, system, at, root, lines, host, component, marks),
            "candidates": [_brief(x) for x in ranked[1:4]],
            "unexplained": [_brief(x) for x in unexplained[:4]]}


def _recovery(db, system, at, root, lines, host, component, marks) -> list[dict]:
    """The first signs of recovery after the event (up to RECOVERY_MIN): AMQP availability UP after a DOWN,
    BIT back to ok after errors, the failed process started again, the recorder recording again, and when
    the event's own errors stopped. `marks`: marker_minute rows up to RECOVERY_MIN after the event."""
    end = at + dt.timedelta(minutes=RECOVERY_MIN)
    hosts = {host} | {x["host"] for x in lines if x["layer"] == "edge"}
    out = []
    down_hosts = {x["host"] for x in lines if x.get("cat") == "amqp_down"}
    for r in marks:
        if (r["subject"] in ("amqp_up", "recorder_start") and r["host"] in hosts and at < r["t0"] <= end
                and (r["subject"] != "amqp_up" or r["host"] in down_hosts)):
            out.append({"t": r["t0"], "label": f"{r['host']} {r['component']}", "cat_label": "Recovery", "role": "recovery",
                        "text": ("AMQP availability UP" + (f" (retries:{r['retries']})" if r["retries"] else ""))
                        if r["subject"] == "amqp_up" else "Smart Recorder Start: recording again"})
            break
    if db.has_table("bit_minute"):
        bad_since, seen = {}, set()
        for b in db.records(f"""SELECT host, "of", minute, ok, bad, codes FROM bit_minute
                                WHERE system = ? AND minute >= ? AND minute <= ?
                                  AND host IN ({", ".join("?" * len(hosts))}) ORDER BY minute""",
                            [system, at - dt.timedelta(minutes=30), end, *hosts]):
            k, m = (b["host"], b["of"]), _ts(b["minute"])
            if b["bad"]:
                bad_since.setdefault(k, (m, b["codes"]))
            elif b["ok"] and k in bad_since and m > at and k not in seen:
                seen.add(k)                        # the first recovery of each BIT verdict only
                since, codes = bad_since.pop(k)
                out.append({"t": m, "label": f"{b['host']} BIT", "cat_label": "Recovery", "role": "recovery",
                            "text": f"Component {b['of']} ok again (errors "
                                    f"{{{', '.join(c for c in (codes or []) if c)}}} since {since:%H:%M} UTC)"})
    procs = {root["component"]} if root else set()
    procs.add(component)
    for r in db.records("""SELECT host, subject, min(t0) AS t0 FROM problem_minute
                           WHERE system = ? AND kind = 'lifecycle' AND minute >= date_trunc('minute', CAST(? AS TIMESTAMP))
                             AND minute <= ? AND t0 > ? AND regexp_matches(example, '^(re)?starting ')
                           GROUP BY ALL ORDER BY t0""", [system, at, end, at]):
        if r["subject"] in procs and r["host"] in hosts:
            out.append({"t": _ts(r["t0"]), "label": f"{r['host']} {r['subject']}", "cat_label": "Recovery", "role": "recovery",
                        "text": "process started again"})
            procs.discard(r["subject"])
    last = db.records("""SELECT max(t1) AS t1, count(DISTINCT minute) AS mins FROM problem_minute
                         WHERE system = ? AND host = ? AND component = ? AND kind = 'problem'
                           AND sev_rank(sev) >= sev_rank('ERROR') AND minute >= date_trunc('minute', CAST(? AS TIMESTAMP))
                           AND minute <= ?""", [system, host, component, at, end])
    if last and last[0]["t1"]:
        t1 = _ts(last[0]["t1"])
        still = t1 >= end - dt.timedelta(minutes=2)
        out.append({"t": t1, "label": f"{host} {component}", "cat_label": "Still failing" if still else "Recovery", "role": "error" if still else "recovery",
                    "text": f"errors still logged {RECOVERY_MIN} min after the event" if still
                    else f"last error of {component} (errors in {last[0]['mins']} of the minutes after the event)"})
    out.sort(key=lambda r: r["t"])
    return out[:6]


def _silences(db, system, start, end, at, node_of) -> list[dict]:
    """Components on the chain that logged steadily in the hour before the window, then had a gap of 3+
    minutes inside it (stopped, hung or lost their input)."""
    rows = db.records("""
        SELECT layer, host, component, list(DISTINCT minute ORDER BY minute) AS mins
        FROM activity_minute WHERE system = ? AND minute >= ? AND minute <= ? GROUP BY ALL""",
                      [system, start - dt.timedelta(minutes=60), end])
    hi = _ts(db.scalar("SELECT max(minute) FROM activity_minute WHERE system = ?", [system]))
    out = []
    for r in rows:
        s = node_of(r["layer"], r["host"], r["component"])
        if not s:
            continue
        mins = [_ts(m) for m in r["mins"]]
        prior = sum(1 for m in mins if m < start)
        if prior < 30:                               # not a steady logger: a gap means nothing
            continue
        inside = [m for m in mins if start <= m <= end]
        edge = min(end, hi) if hi else end
        prev, best = max((m for m in mins if m < start), default=start), None
        for m in inside + [edge + dt.timedelta(minutes=1)]:
            gap = (m - prev).total_seconds() / 60 - 1
            if gap >= 3 and (best is None or gap > best[2]):
                best = (prev + dt.timedelta(minutes=1), m, gap)
            prev = m
        if not best:
            continue
        g0, g1, n = best
        g0 = max(g0, start)
        ongoing = g1 > edge
        out.append({"t0": g0, "t1": min(g1, edge), "n": 0, "layer": r["layer"], "host": r["host"],
                    "component": r["component"], "sev": "WARNING", "kind": "silent", "cat": "silent",
                    "service": None if s == "self" else s,
                    "text": f"no log lines for {round(n)} min" + (" (still quiet at the end of the window)" if ongoing else ""),
                    "example": ""})
    return out


def jsonable(v):
    """Datetimes as 'YYYY-MM-DD HH:MM:SS.mmm' (like the rest of the API), recursively."""
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ", timespec="milliseconds")
    if isinstance(v, dict):
        return {k: jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    return v
