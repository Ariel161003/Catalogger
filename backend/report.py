"""The Report tab: a summary of the problems in a time range, with an explanation and a suggestion each.

Built from:
  * rules (report_rules.toml): known messages -> what they mean, what to check;
  * heuristics: hosts that stopped logging, components that went silent, error bursts (and bursts
    that hit several layers at once);
  * everything else at ERROR or worse is listed as "without a known explanation".
Nothing here writes to the database.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import statistics
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import boots
import important
from catalog import NOT_BIT, NOT_BIT_EV, NOT_BIT_PM, BadParam, Where

RULES_PATH = Path(__file__).with_name("report_rules.toml")
LEVELS = ["critical", "warning", "info", "harmless"]
LEVEL_RANK = {lv: i for i, lv in enumerate(LEVELS)}
LAYERS = ["edge", "network", "backend"]

QUIET_MINUTES = 20          # a host writing nothing for this long is reported (edge / backend only)
QUIET_CRITICAL_MINUTES = 60
MAX_VARIANTS = 10


# ------------------------------------------------------------------ rules
@dataclass
class Rule:
    id: str
    title: str
    level: str
    match: re.Pattern
    match_src: str
    meaning: str
    suggestion: str
    layer: str | None = None
    component: re.Pattern | None = None
    component_src: str | None = None
    all_levels: bool = False
    min_count: int = 1
    events_text: str | None = None

    def applies(self, layer, component, message) -> bool:
        if self.layer and layer != self.layer:
            return False
        if self.component and not self.component.fullmatch(component or ""):
            return False
        return bool(self.match.search(message or ""))


class Rules:
    """report_rules.toml, re-read whenever the file changes."""

    def __init__(self, path: Path = RULES_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._mtime = None
        self._rules: list[Rule] = []

    def get(self) -> list[Rule]:
        with self._lock:
            m = self.path.stat().st_mtime
            if m != self._mtime:
                self._rules = self._load()
                self._mtime = m
            return self._rules

    def _load(self) -> list[Rule]:
        try:
            raw = tomllib.loads(self.path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise BadParam(f"{self.path.name}: {e}") from None
        out, seen = [], set()
        for i, r in enumerate(raw.get("rule", []), 1):
            where = f"{self.path.name}, rule {i} ({r.get('id', 'no id')})"
            for k in ("id", "title", "level", "match", "meaning", "suggestion"):
                if not r.get(k):
                    raise BadParam(f"{where}: '{k}' is missing")
            if r["id"] in seen:
                raise BadParam(f"{where}: id used twice")
            seen.add(r["id"])
            if r["level"] not in LEVEL_RANK:
                raise BadParam(f"{where}: level must be one of {', '.join(LEVELS)}")
            if r.get("layer") and r["layer"] not in LAYERS:
                raise BadParam(f"{where}: layer must be one of {', '.join(LAYERS)}")
            if r.get("all_levels") and not (r.get("layer") or r.get("component")):
                raise BadParam(f"{where}: all_levels needs 'layer' or 'component'")
            try:
                match = re.compile(r["match"], re.I)
                comp = re.compile(r["component"], re.I) if r.get("component") else None
            except re.error as e:
                raise BadParam(f"{where}: bad regular expression: {e}") from None
            out.append(Rule(id=r["id"], title=r["title"], level=r["level"], match=match, match_src=r["match"],
                            meaning=r["meaning"].strip(), suggestion=r["suggestion"].strip(),
                            layer=r.get("layer"), component=comp, component_src=r.get("component"),
                            all_levels=bool(r.get("all_levels")), min_count=int(r.get("min_count", 1)),
                            events_text=r.get("events_text")))
        return out


RULES = Rules()


# ------------------------------------------------------------------ helpers
def _rows(db, sql, args):
    """Rows as dicts with real datetimes (Database.records turns them into strings)."""
    cur = db.cursor()
    try:
        cur.execute(sql, list(args))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        cur.close()


def _fmt(t: dt.datetime | None):
    return t.isoformat(sep=" ", timespec="seconds") if t else None


def _dur(minutes: float) -> str:
    m = round(minutes)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(h, 24)
    return f"{d} d {h} h" if h else f"{d} d"


def _nice_bucket(minutes: float) -> int:
    """Bucket size for burst detection: about 150 buckets over the range."""
    want = minutes / 150
    for b in (1, 2, 5, 10, 15, 30, 60, 120, 240):
        if b >= want:
            return b
    return 360


# ------------------------------------------------------------------ the report
_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()
_CACHE_SIZE = 24


def clear_cache():
    with _CACHE_LOCK:
        _CACHE.clear()


def build(db, system: str, start: dt.datetime, end: dt.datetime, ignore_bit: bool = False,
          layers: tuple = tuple(LAYERS), extra_sql: str | None = None, drop: frozenset = frozenset(),
          ev_sql: str | None = None, sel=important.NO_SEL) -> dict:
    """The report, cached until the system's database or the rules file changes.
    "Important logs only": `extra_sql` filters the summary table, `drop` = (host, component) pairs left out of
    the grouped messages (filtering those in Python is much faster than in the raw-line SQL), `ev_sql` = a cheap
    condition for the raw lines (the hidden switch tags)."""
    rules = RULES.get()
    try:
        db_stamp = os.stat(db.path).st_mtime
    except OSError:
        db_stamp = None
    key = (str(db.path), db_stamp, RULES._mtime, system, start, end, ignore_bit, layers, extra_sql, ev_sql, sel)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit:
        return {**hit, "cached": True}
    r = _build(db, system, start, end, rules, ignore_bit, layers, extra_sql, drop, ev_sql, sel)
    with _CACHE_LOCK:
        _CACHE[key] = r
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.pop(next(iter(_CACHE)))
    return r


def _build(db, system: str, start: dt.datetime, end: dt.datetime, rules: list[Rule], ignore_bit: bool = False,
           layers: tuple = tuple(LAYERS), extra_sql: str | None = None, drop: frozenset = frozenset(),
           ev_sql: str | None = None, sel=important.NO_SEL) -> dict:
    t0 = time.perf_counter()
    layers = tuple(l for l in LAYERS if l in layers)  # the layers this system has (system.toml); fixed names
    lay_sql = f"layer IN ({', '.join(repr(l) for l in layers)})"     # raw lines (ev)
    sum_sql = f"{lay_sql} AND {extra_sql}" if extra_sql else lay_sql  # summary table: extra_sql is cheap there
    keep = f"{sum_sql} AND {NOT_BIT}" if ignore_bit else sum_sql   # for activity_minute (no message column)
    bit_sql = f"{sum_sql} AND NOT ({NOT_BIT})" if ignore_bit else "FALSE"   # the BIT lines left out
    minutes = max(1.0, (end - start).total_seconds() / 60)
    findings: list[dict] = []

    # ---- every WARNING+ message shape in the range (noise and supervisor echoes excluded)
    w = Where(db.skew_pad, system).time(start, end).add("NOT is_echo").add("NOT noise").min_sev("WARNING")
    w.add(lay_sql)
    if ev_sql:
        w.add(ev_sql)
    if ignore_bit:
        w.add(NOT_BIT_EV)
    groups = _rows(db, f"""
        SELECT layer, host, component, sev, sum(coalesce(repeat_count, 1)) AS n,
               min(t) AS first_seen, max(t) AS last_seen, any_value(left(message, 1000)) AS example
        FROM ev {w.sql}
        GROUP BY layer, host, component, sev, msg_template(message)""", w.args)

    # ---- rules that also look at INFO / DEBUG lines. One scan for all of them; each is limited to the
    #      concrete components of its layer / component pattern (resolved here, so the scan can use `IN`).
    lvl_rules = [r for r in rules if r.all_levels]
    if lvl_rules:
        comps = [c for c in _rows(db, "SELECT DISTINCT layer, component FROM activity_minute WHERE system = ?", [system])
                 if c["layer"] in layers]
        ors, oargs = [], []
        for r in lvl_rules:
            cs = sorted({c["component"] for c in comps
                         if (not r.layer or c["layer"] == r.layer)
                         and (not r.component or r.component.fullmatch(c["component"] or ""))})
            if cs:
                ors.append(f"(component IN ({', '.join('?' * len(cs))}) AND regexp_matches(message, ?, 'i'))")
                oargs += cs + [r.match_src]
        if ors:
            wa = Where(db.skew_pad, system).time(start, end).add("NOT is_echo").add("NOT noise")
            wa.add("sev = 'INFO'")       # WARNING+ is in `groups` already; DEBUG is millions of heartbeats
            wa.add(lay_sql)
            if ev_sql:
                wa.add(ev_sql)
            if ignore_bit:
                wa.add(NOT_BIT_EV)
            wa.add("(" + " OR ".join(ors) + ")", *oargs)
            for g in _rows(db, f"""
                    SELECT layer, host, component, sev, sum(coalesce(repeat_count, 1)) AS n,
                           min(t) AS first_seen, max(t) AS last_seen, any_value(left(message, 1000)) AS example
                    FROM ev {wa.sql} GROUP BY layer, host, component, sev, msg_template(message)""", wa.args):
                g["_rule"] = next((r for r in lvl_rules if r.applies(g["layer"], g["component"], g["example"])), None)
                groups.append(g)

    if drop:
        groups = [g for g in groups if (g["host"], g["component"]) not in drop]

    # ---- give each group to the first rule that matches it
    by_rule: dict[str, list[dict]] = {}
    unmatched: list[dict] = []
    for g in groups:
        r = g.get("_rule") or next((r for r in rules if r.applies(g["layer"], g["component"], g["example"])), None)
        if r:
            by_rule.setdefault(r.id, []).append(g)
        else:
            unmatched.append(g)

    harmless = []
    for r in rules:
        gs = by_rule.get(r.id)
        if not gs:
            continue
        n = sum(g["n"] for g in gs)
        if n < r.min_count:
            continue
        if r.level == "harmless":
            harmless.append({"id": r.id, "title": r.title, "n": n, "meaning": r.meaning})
            continue
        findings.append(_rule_finding(r, gs, n))

    # ---- totals, per layer, and the same-length period before (for the trend)
    prev_start = start - (end - start)
    totals = _rows(db, f"""
        SELECT layer,
               coalesce(sum(n) FILTER (minute >= ? AND sev IN ('ERROR', 'CRITICAL') AND NOT noise AND {keep}), 0) AS errors,
               coalesce(sum(n) FILTER (minute >= ? AND sev = 'CRITICAL' AND NOT noise AND {keep}), 0) AS critical,
               coalesce(sum(n) FILTER (minute >= ? AND sev = 'WARNING' AND NOT noise AND {keep}), 0) AS warnings,
               coalesce(sum(n) FILTER (minute >= ? AND sev IN ('WARNING', 'ERROR', 'CRITICAL') AND NOT noise AND {bit_sql}), 0) AS bit,
               coalesce(sum(n) FILTER (minute >= ? AND noise), 0) AS noise,
               coalesce(sum(n) FILTER (minute >= ?), 0) AS lines,
               coalesce(sum(n) FILTER (minute < ? AND sev IN ('ERROR', 'CRITICAL') AND NOT noise AND {keep}), 0) AS prev_errors,
               coalesce(sum(n) FILTER (minute < ?), 0) AS prev_lines,
               count(DISTINCT host) FILTER (minute >= ?) AS hosts
        FROM activity_minute WHERE system = ? AND minute >= ? AND minute <= ?
        GROUP BY layer""", [start] * 6 + [start] * 2 + [start, system, prev_start, end])
    totals = [t for t in totals if t["layer"] in layers]
    tot = {k: sum(t[k] for t in totals) for k in ("errors", "critical", "warnings", "bit", "noise", "lines", "prev_errors", "prev_lines")}

    # ---- hosts: coverage, and stretches with no logs at all
    findings += _host_findings(db, system, start, end, layers)
    findings += _missing_layer_findings(db, system, layers)
    findings += _reboot_findings(db, system, start, end, layers)
    # ---- components that went silent
    findings += _silent_finding(db, system, start, end, minutes, keep)
    # ---- error bursts
    findings += _burst_findings(db, system, start, end, minutes, keep)

    # ---- per layer: errors and critical lines per service, and the messages behind them
    sections = _layer_sections(db, system, start, end, layers, extra_sql, ignore_bit, sel)

    findings.sort(key=lambda f: (LEVEL_RANK[f["level"]], -f.get("n", 0)))
    for i, f in enumerate(findings):
        f["key"] = f"f{i}"

    unmatched.sort(key=lambda g: -g["n"])
    unexplained = [_variant(g) for g in unmatched if g["sev"] in ("ERROR", "CRITICAL")][:25]
    unexplained_warn = [_variant(g) for g in unmatched if g["sev"] == "WARNING"][:25]

    worst = min((LEVEL_RANK[f["level"]] for f in findings), default=LEVEL_RANK["info"])
    verdict = {0: "problems", 1: "attention"}.get(worst, "healthy")

    layer_rows = []
    for lay in layers:
        t = next((x for x in totals if x["layer"] == lay), None)
        fs = [f for f in findings if lay in f.get("layers", [])]
        layer_rows.append({"layer": lay, "present": bool(t and (t["lines"] or t["prev_lines"])),
                       "lines": t["lines"] if t else 0, "errors": t["errors"] if t else 0,
                       "warnings": t["warnings"] if t else 0, "hosts": t["hosts"] if t else 0,
                       "worst": LEVELS[min((LEVEL_RANK[f["level"]] for f in fs), default=3)] if fs else None,
                       "findings": len(fs)})

    return {
        "system": system, "from": _fmt(start), "to": _fmt(end), "minutes": round(minutes),
        "duration": _dur(minutes), "verdict": verdict, "totals": tot, "ignore_bit": ignore_bit, "important": bool(extra_sql),
        "prev": {"from": _fmt(prev_start), "to": _fmt(start), "covered": tot["prev_lines"] > 0},
        "layers": layer_rows, "findings": findings,
        "unexplained": unexplained, "unexplained_total": sum(g["n"] for g in unmatched if g["sev"] in ("ERROR", "CRITICAL")),
        "unexplained_kinds": sum(1 for g in unmatched if g["sev"] in ("ERROR", "CRITICAL")),
        "unexplained_warnings": unexplained_warn,
        "unexplained_warnings_total": sum(g["n"] for g in unmatched if g["sev"] == "WARNING"),
        "harmless": sorted(harmless, key=lambda h: -h["n"]),
        "bit": _bit_summary(db, system, start, end) if "edge" in layers else None,   # shown with "Ignore BIT checks" too
        "sections": sections,
        "rules_file": RULES_PATH.name, "rules": len(rules),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


MAX_MESSAGES = 40   # message shapes listed per layer


def _layer_sections(db, system, start, end, layers, extra_sql, ignore_bit, sel=important.NO_SEL) -> dict:
    """Per layer: CRITICAL / ERROR lines per service, and the message shapes behind them (top MAX_MESSAGES,
    critical first). The edge is limited to the important services by `extra_sql` (server.api_report).
    The interrogator card's LR communication errors are logged below ERROR level but count as errors,
    as on the Critical events map and timeline."""
    keep = f"({extra_sql})" if extra_sql else "TRUE"
    lay_sql = f"layer IN ({', '.join(repr(l) for l in layers)})"
    rows = _rows(db, f"""
        SELECT layer, host, component, sev, tpl, n, t0, t1, example
        FROM problem_minute WHERE system = ? AND minute >= date_trunc('minute', CAST(? AS TIMESTAMP)) AND minute <= ?
          AND kind = 'problem' AND sev IN ('ERROR', 'CRITICAL') AND NOT noise AND {lay_sql} AND {keep}
          {f"AND {NOT_BIT_PM}" if ignore_bit else ""}""", [system, start, end]) if db.has_table("problem_minute") else []
    msgs = _merge_reports(rows)
    services = []
    if "edge" in layers and db.has_table("marker_minute"):
        card = _rows(db, f"""
            SELECT 'edge' AS layer, host, component, 'ERROR' AS sev, sum(n) AS n, min(t0) AS first, max(t1) AS last,
                   any_value(example) AS example
            FROM marker_minute WHERE system = ? AND subject = 'lr_comm'
              AND minute >= date_trunc('minute', CAST(? AS TIMESTAMP)) AND minute <= ?
            GROUP BY ALL""", [system, start, end])
        msgs += [dict(c, card=True) for c in card if important.is_important(c["host"], c["component"], sel)]   # no tag column here
    by: dict = {}
    for m in msgs:
        x = by.get((m["layer"], m["host"], m["component"]))
        if x is None:
            x = by[(m["layer"], m["host"], m["component"])] = {"layer": m["layer"], "host": m["host"], "component": m["component"],
                                                               "critical": 0, "errors": 0, "first": m["first"], "last": m["last"]}
            services.append(x)
        x["critical" if m["sev"] == "CRITICAL" else "errors"] += m["n"]
        if m.get("card"):
            x["card_errors"] = m["n"]
        x["first"], x["last"] = min(x["first"], m["first"]), max(x["last"], m["last"])
    out = {}
    for lay in layers:
        ss = sorted((s for s in services if s["layer"] == lay), key=lambda s: (-s["critical"], -s["errors"]))
        ms = sorted((m for m in msgs if m["layer"] == lay), key=lambda m: (m["sev"] != "CRITICAL", -m["n"]))
        out[lay] = {
            "critical": sum(s["critical"] for s in ss), "errors": sum(s["errors"] for s in ss),
            "services": [dict(s, first=_fmt(s["first"]), last=_fmt(s["last"])) for s in ss],
            "messages": [{"host": m["host"], "component": m["component"], "sev": m["sev"], "n": m["n"], "parts": m.get("parts", 1),
                          "first": _fmt(m["first"]), "last": _fmt(m["last"]), "example": (m["example"] or "")[:600]}
                         for m in ms[:MAX_MESSAGES]],
            "message_kinds": len(ms),
        }
    return out


_TELLING = re.compile(r"exception|error|fail|can'?t|cannot|timed? ?out|refused|lost|missed|crash|denied", re.I)


def _merge_reports(rows: list[dict]) -> list[dict]:
    """problem_minute rows -> message shapes over the range, one multi-line report counted once. A RabbitMQ /
    Erlang crash report or a C++ exception dump is stored one event per line, each its own shape: the lines
    of one component with the same severity that start in the same second are one report, shown by its most
    telling line (the rule of the Critical events timeline, rca._merge_bursts)."""
    first = lambda x: (x["example"] or "").split("\n", 1)[0]   # noqa: E731
    def score(x):            # a real sentence beats an indented Erlang term / a bare line
        t = first(x)
        return (not t[:1].isspace() and len(t.strip()) > 15, bool(_TELLING.search(t)), any(c.isalpha() for c in t[:20]), x["n"], -len(t))
    bursts: dict = {}
    for x in rows:
        bursts.setdefault((x["layer"], x["host"], x["component"], x["sev"], x["t0"].replace(microsecond=0)), []).append(x)
    shapes: dict = {}
    for g in bursts.values():
        best = max(g, key=score)
        k = (best["layer"], best["host"], best["component"], best["sev"], best["tpl"])
        m = shapes.get(k)
        if m is None:
            m = shapes[k] = {"layer": best["layer"], "host": best["host"], "component": best["component"], "sev": best["sev"],
                             "n": 0, "first": best["t0"], "last": best["t1"], "example": best["example"], "parts": 1}
        m["n"] += max(x["n"] for x in g)
        m["first"], m["last"] = min(m["first"], min(x["t0"] for x in g)), max(m["last"], max(x["t1"] for x in g))
        m["parts"] = max(m["parts"], len(g))
    return list(shapes.values())


BIT_MACHINES = {"interrogator": "Int", "analyzer": "Ana"}
BIT_GAP_MIN = 3     # a red stretch goes on over up to this many minutes without a BIT result (not over a green one)


def _bit_summary(db, system, start, end) -> dict | None:
    """BIT verdicts (bit_minute: bit_status's "Component interrogator ok / errors: {..}", one about every 10 s)
    per machine and for the whole edge: how many had errors, the time BIT was red (minutes with any error
    verdict), and the longest red stretch. Same rule as the timeline's BIT strip: red = any error verdict."""
    if not db.has_table("bit_minute"):
        return None
    rows = _rows(db, f"""
        SELECT "of", host, minute, ok, bad, codes FROM bit_minute
        WHERE system = ? AND minute >= date_trunc('minute', CAST(? AS TIMESTAMP)) AND minute <= ?
          AND "of" IN ({', '.join(repr(k) for k in BIT_MACHINES)})
        ORDER BY minute""", [system, start, end])
    if not rows:
        return None

    def summary(rs, label, hosts):
        per_min: dict = {}
        codes: dict[str, int] = {}
        for r in rs:
            m = per_min.setdefault(r["minute"], [0, 0])
            m[0] += r["ok"]; m[1] += r["bad"]
            for c in {x.strip() for cs in (r["codes"] or []) for x in str(cs).split(",") if x.strip()}:
                codes[c] = codes.get(c, 0) + 1            # minutes in which this code was reported
        stretches, cur = [], None
        for minute in sorted(per_min):
            ok, bad = per_min[minute]
            if bad:
                if cur and (minute - cur[1]).total_seconds() / 60 <= BIT_GAP_MIN:
                    cur[1] = minute
                else:
                    cur = [minute, minute]
                    stretches.append(cur)
            elif ok:
                cur = None                                 # a green minute ends the stretch
        red = sum(1 for v in per_min.values() if v[1])
        longest = max(stretches, key=lambda s: s[1] - s[0], default=None)
        lmin = (longest[1] - longest[0]).total_seconds() / 60 + 1 if longest else 0
        return {
            "who": label, "hosts": sorted(hosts),
            "checks": sum(v[0] + v[1] for v in per_min.values()), "bad": sum(v[1] for v in per_min.values()),
            "minutes": len(per_min), "red_minutes": red, "red": _dur(red) if red else "0",
            "red_pct": round(100 * red / len(per_min), 1) if per_min else 0, "stretches": len(stretches),
            "longest": {"from": _fmt(longest[0]), "to": _fmt(longest[1] + dt.timedelta(minutes=1)), "minutes": round(lmin),
                        "duration": _dur(lmin)} if longest else None,
            "first_red": _fmt(stretches[0][0]) if stretches else None, "last_red": _fmt(stretches[-1][1]) if stretches else None,
            "codes": [{"code": c, "minutes": n} for c, n in sorted(codes.items(), key=lambda kv: -kv[1])],
        }

    machines = [summary([r for r in rows if r["of"] == of], label, {r["host"] for r in rows if r["of"] == of})
                for of, label in BIT_MACHINES.items() if any(r["of"] == of for r in rows)]
    edge = summary(rows, "Edge", {r["host"] for r in rows}) if len(machines) > 1 else None
    return {"machines": machines, "edge": edge, "gap_minutes": BIT_GAP_MIN}


def _variant(g):
    return {"layer": g["layer"], "host": g["host"], "component": g["component"], "sev": g["sev"], "n": g["n"],
            "first": _fmt(g["first_seen"]), "last": _fmt(g["last_seen"]), "example": (g["example"] or "")[:400]}


def _rule_finding(r: Rule, gs: list[dict], n: int) -> dict:
    gs = sorted(gs, key=lambda g: -g["n"])
    hosts = sorted({g["host"] for g in gs})
    comps = sorted({g["component"] for g in gs})
    layers = sorted({g["layer"] for g in gs}, key=LAYERS.index)
    sevs = {g["sev"] for g in gs}
    return {
        "kind": "rule", "id": r.id, "level": r.level, "title": r.title, "meaning": r.meaning,
        "suggestion": r.suggestion, "n": n, "first": _fmt(min(g["first_seen"] for g in gs)),
        "last": _fmt(max(g["last_seen"] for g in gs)), "hosts": hosts, "components": comps, "layers": layers,
        "variants": [_variant(g) for g in gs[:MAX_VARIANTS]], "more_variants": max(0, len(gs) - MAX_VARIANTS),
        "events": {"layer": layers[0] if len(layers) == 1 else "", "host": hosts[0] if len(hosts) == 1 else "",
                   "component": comps[0] if len(comps) == 1 else "",
                   "min_sev": "" if sevs - {"WARNING", "ERROR", "CRITICAL"} else ("WARNING" if "WARNING" in sevs else "ERROR"),
                   "text": r.events_text or ""},
    }


_UNPLANNED = re.compile(r"power|fail|panic|watchdog|crash|exception|hw|hardware|unknown|abnormal", re.I)


def _reboot_findings(db, system, start, end, layers) -> list[dict]:
    """Switch reboots in the range (backend/boots.py)."""
    if "network" not in layers:
        return []
    rows = []
    for sw in boots.per_switch(db, system):
        for b in sw["boots"]:
            at = b["t"] or b["requested_at"]
            if at and start <= dt.datetime.fromisoformat(at) <= end:
                rows.append({"host": sw["host"], "t": at, "requested_at": b["requested_at"], "requested": b["requested"],
                             "reason": b["reason"], "how": ", ".join(b["how"]), "exact": b["exact"]})
    if not rows:
        return []
    rows.sort(key=lambda r: r["t"])
    # unplanned: nobody asked for it, or the switch says power / crash / watchdog
    unplanned = [r for r in rows if not r["requested_at"] or (r["reason"] and _UNPLANNED.search(r["reason"]))]
    hosts = sorted({r["host"] for r in rows})
    return [{
        "kind": "reboot", "id": "switch-reboots", "level": "critical" if unplanned else "warning",
        "title": f"Switch reboot{'s' if len(rows) > 1 else ''}: " + ", ".join(
            f"{h} ×{sum(r['host'] == h for r in rows)}" if sum(r['host'] == h for r in rows) > 1 else h for h in hosts),
        "meaning": "A switch restarted. While it boots (a few minutes) everything connected through it is cut off: the "
                   "edge machines, the BE and the data diode, depending on which switch."
                   + (" At least one reboot was not asked for, or the switch reports power loss, a crash or a watchdog."
                      if unplanned else " Each one was asked for (a reboot command)."),
        "suggestion": "Check the edge and BE logs in the minutes after each reboot on the Timeline. For an unplanned reboot "
                      "look at the reason (power cycle = power loss: check the power feed and the PSUs) and at the switch's "
                      "last lines before it. A reboot someone asked for shows who in 'Requested'.",
        "n": len(rows), "first": rows[0]["t"], "last": rows[-1]["t"], "hosts": hosts, "components": [],
        "layers": ["network"], "reboots": rows,
        "events": {"layer": "network", "host": hosts[0] if len(hosts) == 1 else "", "component": "", "min_sev": "", "text": ""},
    }]


def _missing_layer_findings(db, system, layers) -> list[dict]:
    """A layer the system should have (system.toml) with no logs loaded at all."""
    have = {r["layer"] for r in _rows(db, "SELECT DISTINCT layer FROM activity_minute WHERE system = ?", [system])}
    what = {"network": ("switch", "the switches' PuTTY captures (SW-logs)", "switch_logs"),
            "backend": ("BE (Kubernetes)", "the BE Elasticsearch snapshot, exported with be_export.py", "be_logs"),
            "edge": ("edge", "the Ana / Int extracted_logs exports", None)}
    out = []
    for lay in layers:
        if lay in have:
            continue
        name, src, flag = what[lay]
        out.append({
            "kind": "missing-layer", "id": f"missing-{lay}", "level": "warning",
            "title": f"No {name} logs were loaded for this system",
            "meaning": f"This system is set up as having {name} logs, but none are in the database, so that part of the system can't be checked.",
            "suggestion": f"Load {src} (Data tab)." + (f" If this system has no {name} logs, untick it in the Data tab's System settings ({flag} in system.toml)." if flag else ""),
            "n": 0, "first": None, "last": None, "hosts": [], "components": [], "layers": [lay],
        })
    return out


def _host_findings(db, system, start, end, layers=tuple(LAYERS)) -> list[dict]:
    out = []
    cover = [c for c in _rows(db, """
        SELECT layer, host, min(minute) AS first_log, max(minute) AS last_log
        FROM activity_minute WHERE system = ? GROUP BY ALL""", [system]) if c["layer"] in layers]
    active = _rows(db, """
        SELECT host, list(DISTINCT minute ORDER BY minute) AS minutes
        FROM activity_minute WHERE system = ? AND minute >= ? AND minute <= ? AND layer <> 'network'
        GROUP BY host""", [system, start, end])
    act = {a["host"]: a["minutes"] for a in active}
    not_covered = []
    host_gaps = {}
    for c in cover:
        h, lay = c["host"], c["layer"]
        if c["last_log"] < start or c["first_log"] > end:
            not_covered.append(c)
            continue
        if lay == "network":                 # switches only log when something happens
            continue
        mins = act.get(h, [])
        # edges: before the first / after the last minute in range, only if the host has logs beyond the range
        pts = ([start] if c["first_log"] < start else []) + mins + ([end] if c["last_log"] > end else [])
        gaps = [(a, b, (b - a).total_seconds() / 60) for a, b in zip(pts, pts[1:])
                if (b - a).total_seconds() / 60 >= QUIET_MINUTES]
        if gaps:
            host_gaps[h] = (c, gaps)

    # A stretch in which NO machine logged is more likely missing logs (or a site-wide outage) than one
    # machine failing: report those stretches once, and each machine only for the silence that is its own.
    # Machines whose logs cover the range: all of them must be silent for a stretch to be shared.
    covering = [c for c in cover if c["layer"] != "network" and c["first_log"] <= end and c["last_log"] >= start]
    shared_iv = []
    if len(covering) > 1 and all(c["host"] in host_gaps for c in covering):
        shared_iv = [(a, b) for a, b, _ in host_gaps[covering[0]["host"]][1]]
        for c in covering[1:]:
            shared_iv = _intersect(shared_iv, [(a, b) for a, b, _ in host_gaps[c["host"]][1]])
        shared_iv = [(a, b) for a, b in shared_iv if (b - a).total_seconds() / 60 >= QUIET_MINUTES]
    for h, (c, gaps) in list(host_gaps.items()):
        own = []
        for a, b, _ in gaps:
            for x, y in _subtract((a, b), shared_iv):
                g = (y - x).total_seconds() / 60
                if g >= QUIET_MINUTES:
                    own.append((x, y, g))
        host_gaps[h] = (c, own)
    if shared_iv:
        merged = [[a, b, {c["host"] for c in covering}] for a, b in shared_iv]
        longest = max((b - a).total_seconds() / 60 for a, b, _ in merged)
        total = sum((b - a).total_seconds() / 60 for a, b, _ in merged)
        hosts = sorted(c["host"] for c in covering)
        layers = sorted({c["layer"] for c in covering}, key=LAYERS.index)
        out.append({
            "kind": "quiet-all", "id": "quiet-all", "level": "warning",
            "title": f"No machine wrote logs for {_dur(longest)}" + (f" ({len(merged)} times, {_dur(total)} in all)" if len(merged) > 1 else ""),
            "meaning": "In these stretches none of the machines wrote anything. Either the logs collected for this system don't cover them (the most common reason: exports from different days), or the whole site was down (power, network).",
            "suggestion": "Check the dates of the exports that were loaded (Data tab → source files). If they should cover these stretches, look at the last lines before each stretch and the first after it on every machine: start-up messages everywhere mean a site-wide restart.",
            "n": round(total), "first": _fmt(merged[0][0]), "last": _fmt(merged[-1][1]),
            "hosts": hosts, "components": [], "layers": layers,
            "gaps": [{"from": _fmt(a), "to": _fmt(b), "duration": _dur((b - a).total_seconds() / 60)}
                     for a, b, _ in sorted(merged, key=lambda m: m[0] - m[1])[:10]],
        })

    for h, (c, gaps) in host_gaps.items():
        if not gaps:
            continue
        lay = c["layer"]
        longest = max(g[2] for g in gaps)
        total = sum(g[2] for g in gaps)
        level = "critical" if longest >= QUIET_CRITICAL_MINUTES else "warning"
        out.append({
            "kind": "quiet-host", "id": f"quiet-{h}", "level": level,
            "title": f"{h} wrote no logs for {_dur(longest)}" + (f" ({len(gaps)} times, {_dur(total)} in all)" if len(gaps) > 1 else ""),
            "meaning": "This machine normally writes log lines every minute, and in these stretches it wrote nothing at all, in any component, while other machines kept logging. That usually means it was off, rebooting, frozen, or its logging stopped.",
            "suggestion": "Open each stretch on the Timeline. Look at the last lines before it and the first lines after (start-up messages mean a reboot). On the edge machines, the Windows event log (shutdown / boot events) tells whether the machine was restarted.",
            "n": round(total), "first": _fmt(gaps[0][0]), "last": _fmt(gaps[-1][1]),
            "hosts": [h], "components": [], "layers": [lay],
            "gaps": [{"from": _fmt(a), "to": _fmt(b), "duration": _dur(g)} for a, b, g in sorted(gaps, key=lambda x: -x[2])[:10]],
            "events": {"layer": lay, "host": h, "component": "", "min_sev": "", "text": ""},
        })
    if not_covered:
        out.append({
            "kind": "not-covered", "id": "not-covered", "level": "info",
            "title": f"No logs loaded for {len(not_covered)} host{'s' if len(not_covered) > 1 else ''} in this range",
            "meaning": "These hosts have logs in the database, but none in this time range: the loaded files don't cover it. This is about what was collected, not about the machines.",
            "suggestion": "If this range matters for these hosts, load logs that cover it (Data tab).",
            "n": 0, "first": None, "last": None,
            "hosts": [c["host"] for c in not_covered], "components": [],
            "layers": sorted({c["layer"] for c in not_covered}, key=LAYERS.index),
            "coverage": [{"layer": c["layer"], "host": c["host"], "from": _fmt(c["first_log"]), "to": _fmt(c["last_log"])} for c in not_covered],
        })
    return out


def _intersect(xs, ys):
    """Intersection of two sorted lists of (start, end) intervals."""
    out, i, j = [], 0, 0
    while i < len(xs) and j < len(ys):
        a, b = max(xs[i][0], ys[j][0]), min(xs[i][1], ys[j][1])
        if a < b:
            out.append((a, b))
        if xs[i][1] < ys[j][1]:
            i += 1
        else:
            j += 1
    return out


def _subtract(iv, cuts):
    """(start, end) minus the sorted, non-overlapping intervals in `cuts`."""
    a, b = iv
    out = []
    for x, y in cuts:
        if y <= a or x >= b:
            continue
        if x > a:
            out.append((a, x))
        a = max(a, y)
    if a < b:
        out.append((a, b))
    return out


def _silent_finding(db, system, start, end, minutes, keep="TRUE") -> list[dict]:
    lookback = max(minutes * 4, 24 * 60)
    silent = _rows(db, f"""
        WITH prev AS (
            SELECT layer, host, component, count(DISTINCT minute) AS active_minutes, max(minute) AS last_seen
            FROM activity_minute WHERE system = ? AND minute >= ? AND minute < ? AND {keep} GROUP BY ALL),
        cur AS (SELECT DISTINCT host, component FROM activity_minute WHERE system = ? AND minute >= ? AND minute <= ?),
        hcur AS (SELECT DISTINCT host FROM activity_minute WHERE system = ? AND minute >= ? AND minute <= ?)
        SELECT p.* FROM prev p SEMI JOIN hcur USING (host) ANTI JOIN cur USING (host, component)
        WHERE p.active_minutes * ? >= 3 * ?
        ORDER BY p.layer, p.host, p.component""",
        [system, start - dt.timedelta(minutes=lookback), start, system, start, end, system, start, end, minutes, lookback])
    if not silent:
        return []
    return [{
        "kind": "silent", "id": "silent", "level": "warning",
        "title": f"{len(silent)} component{'s' if len(silent) > 1 else ''} stopped logging",
        "meaning": "Each of these logged regularly before this range and wrote nothing during it, while its machine kept logging. A component that stops logging has usually stopped running, or hangs.",
        "suggestion": "For each, open its host on the Timeline (group by component) to see when it stopped, then read its last lines. Check whether supervisor stopped it on purpose (e.g. a recorder stopped by command) before treating it as a fault.",
        "n": len(silent), "first": None, "last": None,
        "hosts": sorted({s["host"] for s in silent}), "components": sorted({s["component"] for s in silent}),
        "layers": sorted({s["layer"] for s in silent}, key=LAYERS.index),
        "silent": [{"layer": s["layer"], "host": s["host"], "component": s["component"], "last": _fmt(s["last_seen"])} for s in silent],
        "events": {"layer": "", "host": "", "component": "", "min_sev": "", "text": ""},
    }]


def _burst_findings(db, system, start, end, minutes, keep="TRUE") -> list[dict]:
    """Stretches where a layer's error rate jumps far above its usual level in this range."""
    size = _nice_bucket(minutes)
    rows = _rows(db, f"""
        SELECT time_bucket(INTERVAL '{size} minutes', minute) AS b, layer, host, component,
               coalesce(sum(n) FILTER (sev IN ('ERROR', 'CRITICAL') AND NOT noise AND {keep}), 0) AS n
        FROM activity_minute
        WHERE system = ? AND minute >= ? AND minute <= ?
        GROUP BY ALL""", [system, start, end])
    if not rows:
        return []
    per_layer: dict[str, dict] = {}
    for r in rows:                         # every time slot in which the layer logged anything
        per_layer.setdefault(r["layer"], {}).setdefault(r["b"], []).append(r)

    bursts = []
    for lay, buckets in per_layer.items():
        counts = {b: sum(x["n"] for x in xs) for b, xs in buckets.items()}
        # usual level = median over the slots in which this layer was logging (gaps in the logs don't count)
        base = statistics.median(counts.values())
        thr = max(20, base * 5)
        hot = sorted(b for b, c in counts.items() if c >= thr)
        longest_ok = max(1, len(counts) // 3)   # a "burst" covering a third of the range is the normal level
        # merge neighbouring hot buckets into one burst
        run = []
        for b in hot + [None]:
            if run and (b is None or (b - run[-1]).total_seconds() / 60 > size):
                if len(run) > longest_ok:
                    run = [] if b is None else [b]
                    continue
                xs = [x for rb in run for x in buckets[rb]]
                comp = {}
                for x in xs:
                    comp[(x["host"], x["component"])] = comp.get((x["host"], x["component"]), 0) + x["n"]
                top = sorted(((k, v) for k, v in comp.items() if v), key=lambda kv: -kv[1])[:5]
                bursts.append({"layer": lay, "from": run[0], "to": run[-1] + dt.timedelta(minutes=size),
                               "n": sum(x["n"] for x in xs), "base": base * len(run),
                               "top": [{"host": h, "component": c, "n": n} for (h, c), n in top]})
                run = []
            if b is not None:
                run.append(b)
    if not bursts:
        return []

    # bursts of different layers that overlap (±1 bucket) are one incident
    bursts.sort(key=lambda b: b["from"])
    incidents = []
    for b in bursts:
        pad = dt.timedelta(minutes=size)
        inc = next((i for i in incidents if b["from"] <= i["to"] + pad and b["to"] >= i["from"] - pad), None)
        if inc:
            inc["parts"].append(b)
            inc["from"], inc["to"] = min(inc["from"], b["from"]), max(inc["to"], b["to"])
        else:
            incidents.append({"from": b["from"], "to": b["to"], "parts": [b]})
    incidents.sort(key=lambda i: -sum(p["n"] for p in i["parts"]))

    out = []
    for inc in incidents[:6]:
        layers = sorted({p["layer"] for p in inc["parts"]}, key=LAYERS.index)
        n = sum(p["n"] for p in inc["parts"])
        multi = len(layers) > 1
        order = sorted(inc["parts"], key=lambda p: p["from"])
        first = order[0]
        dur = (inc["to"] - inc["from"]).total_seconds() / 60
        title = f"Error burst {_fmt(inc['from'])[5:16]} for {_dur(dur)}: " + ", ".join(layers)
        if multi:
            first_note = f"It shows first in the {first['layer']} layer ({_fmt(first['from'])[11:16]})" \
                if len({p["from"] for p in order}) > 1 else "All layers start in the same time slot"
            sugg = (f"Several layers had an error burst at the same time, so look for one common cause (network, power, a shared service). "
                    f"{first_note}: start there. Open the burst on the Timeline and read the first errors of each layer in time order.")
        else:
            sugg = ("Open the burst on the Timeline and read the first errors in it: the components listed below wrote the most. "
                    "Errors that start together in several components usually share one cause; the earliest one is the best lead.")
        out.append({
            # one layer: usually the same story as a rule finding, told by time; several layers: a lead of its own
            "kind": "burst", "id": f"burst-{inc['from']:%Y%m%d%H%M}", "level": "warning" if multi else "info",
            "title": title,
            "meaning": f"The error rate in {'these layers' if multi else 'this layer'} was far above its usual level in this range "
                       f"({n:,} errors in {_dur(dur)}; about {round(sum(p['base'] for p in inc['parts'])):,} would be usual).",
            "suggestion": sugg, "n": n, "first": _fmt(inc["from"]), "last": _fmt(inc["to"]),
            "hosts": sorted({t["host"] for p in inc["parts"] for t in p["top"]}),
            "components": sorted({t["component"] for p in inc["parts"] for t in p["top"]}), "layers": layers,
            "parts": [{"layer": p["layer"], "from": _fmt(p["from"]), "to": _fmt(p["to"]), "n": p["n"], "top": p["top"]} for p in order],
            "events": {"layer": layers[0] if not multi else "", "host": "", "component": "", "min_sev": "ERROR", "text": ""},
            "zoom": {"from": _fmt(inc["from"] - dt.timedelta(minutes=size)), "to": _fmt(inc["to"] + dt.timedelta(minutes=size))},
        })
    return out
