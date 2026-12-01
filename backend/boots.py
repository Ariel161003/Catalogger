"""Switch reboots, from the switch_boots summary table (db/derived.sql).

Signals of one reboot (shutdown request, routing-engine start, kernel start, SNMP cold start, "System
booted" from show system uptime) arrive within minutes of each other; they are grouped into one reboot.
"""
from __future__ import annotations

import datetime as dt
import re

from catalog import parse_ts

GAP = dt.timedelta(minutes=15)          # signals closer than this belong to the same reboot
_REASON = re.compile(r"last reboot reason: (.+)$", re.I)


def has_table(db) -> bool:
    return bool(db.scalar("SELECT count(*) > 0 FROM duckdb_tables() WHERE table_name = 'switch_boots'"))


def per_switch(db, system: str) -> list[dict]:
    """[{host, logs_from, logs_to, boots: [{t, requested_at, requested, reason, how, exact}], exact}], one per switch."""
    cover = db.records("""SELECT host, min(minute) AS logs_from, max(minute) AS logs_to FROM activity_minute
                          WHERE system = ? AND layer = 'network' GROUP BY host ORDER BY host""", [system])
    if not has_table(db):
        return [dict(c, boots=[], exact=False) for c in cover]
    sig = db.records("SELECT host, t, kind, how, detail FROM switch_boots WHERE system = ? ORDER BY host, t", [system])
    out = []
    for c in cover:
        groups, cur = [], []
        for r in (r for r in sig if r["host"] == c["host"]):
            if cur and parse_ts(r["t"]) - parse_ts(cur[-1]["t"]) > GAP:
                groups.append(cur)
                cur = []
            cur.append(r)
        if cur:
            groups.append(cur)
        boots = []
        for g in groups:
            booted = [r for r in g if r["kind"] == "booted"]
            exact = [r for r in booted if r["how"].startswith("show ")]
            req = next((r for r in g if r["kind"] == "requested"), None)
            reason = next((m[1] for r in g if (m := _REASON.search(r["detail"] or ""))), None)
            if not reason and any(r["how"] == "abnormal shutdown" for r in g):
                reason = "abnormal shutdown (power loss or crash)"
            boots.append({"t": min(r["t"] for r in (exact or booted)) if booted else None,
                          "requested_at": req["t"] if req else None, "requested": req["detail"] if req else None,
                          "reason": reason, "how": sorted({r["how"] for r in g}), "exact": bool(exact)})
        out.append(dict(c, boots=boots, exact=any(b["exact"] for b in boots)))
    return out
