"""The "Important logs only" filter: on the edge, only the services listed in important_services.toml.

The patterns are resolved against the components a system really has (a handful per machine), so the
filter is a small list of (host, component) pairs to leave out, cheap on every table, instead of a regex
over millions of rows.
"""
from __future__ import annotations

import re
import threading
import tomllib
from pathlib import Path

from catalog import BadParam

PATH = Path(__file__).with_name("important_services.toml")
_lock = threading.Lock()
_cfg = {"mtime": None, "machines": []}
_resolved: dict = {}          # (system, db stamp, cfg mtime) -> resolution


def machines() -> list[dict]:
    """[{name, hosts: regex, services: [{name, match: regex, src}]}], re-read when the file changes."""
    with _lock:
        m = PATH.stat().st_mtime
        if m != _cfg["mtime"]:
            try:
                raw = tomllib.loads(PATH.read_text(encoding="utf-8"))
                out = []
                for i, mc in enumerate(raw.get("machine", []), 1):
                    out.append({"name": mc.get("name") or f"machine {i}",
                                "hosts": re.compile(mc["hosts"], re.I),
                                "services": [{"name": s.get("name") or s["match"], "match": re.compile(s["match"], re.I)}
                                             for s in mc.get("services", [])]})
            except (tomllib.TOMLDecodeError, KeyError, re.error, TypeError) as e:
                raise BadParam(f"{PATH.name}: {e}") from None
            _cfg.update(mtime=m, machines=out)
            _resolved.clear()
        return _cfg["machines"]


def resolve(db, system: str) -> dict:
    """Which edge components of this system are important, per host, and which listed services weren't found."""
    ms = machines()
    try:
        stamp = Path(db.path).stat().st_mtime
    except OSError:
        stamp = None
    key = (system, stamp, _cfg["mtime"])
    with _lock:
        if key in _resolved:
            return _resolved[key]
    cur = db.cursor()
    try:
        rows = cur.execute("""SELECT host, list(DISTINCT component ORDER BY component) FROM activity_minute
                              WHERE system = ? AND layer = 'edge' GROUP BY host ORDER BY host""", [system]).fetchall()
    finally:
        cur.close()
    hosts, keep = [], []
    for host, comps in rows:
        m = next((m for m in ms if m["hosts"].search(host)), None)
        if m is None:                               # unknown kind of machine: keep everything
            hosts.append({"host": host, "machine": None, "shown": comps, "missing": []})
            keep += [f"{host}|{c}" for c in comps]
            continue
        shown = [c for c in comps if any(s["match"].search(c) for s in m["services"])]
        missing = [s["name"] for s in m["services"] if not any(s["match"].search(c) for c in comps)]
        hosts.append({"host": host, "machine": m["name"], "shown": shown, "missing": missing,
                      "hidden": [c for c in comps if c not in shown]})
        keep += [f"{host}|{c}" for c in shown]
    res = {"hosts": hosts, "keep": keep}
    with _lock:
        _resolved[key] = res
    return res


def hidden(db, system: str) -> set[tuple[str, str]]:
    """The (host, component) pairs the button leaves out: for filtering rows that are already grouped."""
    return {(h["host"], c) for h in resolve(db, system)["hosts"] for c in h.get("hidden", [])}


def sql(db, system: str) -> str:
    """WHERE condition: non-edge rows, plus the important edge services. Literal values (from the
    database itself, quoted), so it can be dropped into any query without extra parameters."""
    q = lambda v: "'" + str(v).replace("'", "''") + "'"   # noqa: E731
    hidden = [f"({q(h['host'])}, {q(c)})" for h in resolve(db, system)["hosts"] for c in h.get("hidden", [])]
    if not hidden:
        return "TRUE"
    # "not one of the hidden edge (host, component) pairs": a hash anti-join, fast on every table, and it
    # uses only stored columns (switch / BE hosts are never in the list). coalesce: a NULL component is kept.
    return f"coalesce((host, component) NOT IN (SELECT * FROM (VALUES {', '.join(hidden)})), TRUE)"
