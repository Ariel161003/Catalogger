"""The "Important logs only" filter: on the edge, only the services listed in important_services.toml; on the
switches, everything but the tags listed under [network] hide_tags (e.g. SSH login failures).

The patterns are resolved against the components a system really has (a handful per machine), so the
filter is a small list of (host, component) pairs to leave out, cheap on every table, instead of a regex
over millions of rows.
"""
from __future__ import annotations

import json
import re
import threading
import tomllib
from pathlib import Path

from catalog import BadParam

PATH = Path(__file__).with_name("important_services.toml")
_lock = threading.Lock()
_cfg = {"mtime": None, "machines": [], "hide_tags": []}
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
                tags = [str(t) for t in raw.get("network", {}).get("hide_tags", [])]
            except (tomllib.TOMLDecodeError, KeyError, re.error, TypeError, AttributeError) as e:
                raise BadParam(f"{PATH.name}: {e}") from None
            _cfg.update(mtime=m, machines=out, hide_tags=tags)
            _resolved.clear()
        return _cfg["machines"]


# The user's own choice in the "Hide noise" list, on top of the defaults above: (host, component) pairs
# added to the shown services and pairs taken out of them. Sent by the UI as svc_add / svc_drop, JSON
# arrays of "host|component".
NO_SEL = (frozenset(), frozenset())


def parse_sel(q) -> tuple[frozenset, frozenset]:
    """(add, drop) from the request; NO_SEL when there is none."""
    def pairs(key):
        raw = q.get(key)
        if not raw:
            return frozenset()
        try:
            items = json.loads(raw)
            return frozenset(tuple(s.split("|", 1)) for s in items if isinstance(s, str) and "|" in s)
        except (ValueError, TypeError):
            raise BadParam(f"{key} must be a JSON list of \"host|component\"") from None
    return pairs("svc_add"), pairs("svc_drop")


def resolve(db, system: str, sel=NO_SEL) -> dict:
    """Which edge components of this system are shown, per host: the defaults (`default`), changed by the
    user's selection (`sel`). Also the listed services that weren't found, and every component (`all`)."""
    base = _resolve_default(db, system)
    add, drop = sel
    if not add and not drop:
        return base
    hosts, keep = [], []
    for h in base["hosts"]:
        host = h["host"]
        shown = [c for c in h["all"] if ((c in h["default"]) or (host, c) in add) and (host, c) not in drop]
        hosts.append(dict(h, shown=shown, hidden=[c for c in h["all"] if c not in shown]))
        keep += [f"{host}|{c}" for c in shown]
    return {"hosts": hosts, "keep": keep}


def _resolve_default(db, system: str) -> dict:
    """The defaults: important_services.toml resolved against this system's components."""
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
            hosts.append({"host": host, "machine": None, "shown": comps, "missing": [], "hidden": [],
                          "default": comps, "all": comps})
            keep += [f"{host}|{c}" for c in comps]
            continue
        shown = [c for c in comps if any(s["match"].search(c) for s in m["services"])]
        missing = [s["name"] for s in m["services"] if not any(s["match"].search(c) for c in comps)]
        hosts.append({"host": host, "machine": m["name"], "shown": shown, "missing": missing,
                      "hidden": [c for c in comps if c not in shown], "default": shown, "all": comps})
        keep += [f"{host}|{c}" for c in shown]
    res = {"hosts": hosts, "keep": keep}
    with _lock:
        _resolved[key] = res
    return res


def hidden_tags() -> list[str]:
    """Switch syslog tags the button leaves out."""
    machines()
    return _cfg["hide_tags"]


def tag_sql() -> str:
    """WHERE condition leaving out the hidden switch tags; for tables with a `tag` column (ev, activity_minute,
    problem_minute: NULL off the switches, so the coalesce keeps those rows)."""
    tags = hidden_tags()
    if not tags:
        return "TRUE"
    return f"coalesce(tag NOT IN ({', '.join(_lit(t) for t in tags)}), TRUE)"


def _lit(v) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def is_important(host: str, name: str | None, sel=NO_SEL) -> bool:
    """Is this edge component (or supervised process name) one of the shown services of its machine: picked
    by the user (`sel`), else one of the listed services? A host of no listed kind of machine keeps everything
    (as in resolve)."""
    add, drop = sel
    if (host, name) in drop:
        return False
    if (host, name) in add:
        return True
    m = next((m for m in machines() if m["hosts"].search(host or "")), None)
    return m is None or bool(name) and any(s["match"].search(name) for s in m["services"])


def hidden(db, system: str, sel=NO_SEL) -> set[tuple[str, str]]:
    """The (host, component) pairs the button leaves out: for filtering rows that are already grouped."""
    return {(h["host"], c) for h in resolve(db, system, sel)["hosts"] for c in h.get("hidden", [])}


def edge_sql(db, system: str, sel=NO_SEL) -> str:
    """WHERE condition: everything but the edge services the button leaves out (no switch tag filter)."""
    hidden = [f"({_lit(h['host'])}, {_lit(c)})" for h in resolve(db, system, sel)["hosts"] for c in h.get("hidden", [])]
    return f"coalesce((host, component) NOT IN (SELECT * FROM (VALUES {', '.join(hidden)})), TRUE)" if hidden else "TRUE"


def sql(db, system: str, sel=NO_SEL) -> str:
    """WHERE condition: BE rows, switch rows but the hidden tags, and the shown edge services. Literal
    values (from the database itself or the settings file, quoted), so it can be dropped into any query with
    host / component / tag columns, without extra parameters."""
    hidden = [f"({_lit(h['host'])}, {_lit(c)})" for h in resolve(db, system, sel)["hosts"] for c in h.get("hidden", [])]
    # "not one of the hidden edge (host, component) pairs": a hash anti-join, fast on every table, and it
    # uses only stored columns (switch / BE hosts are never in the list). coalesce: a NULL component is kept.
    parts = [f"coalesce((host, component) NOT IN (SELECT * FROM (VALUES {', '.join(hidden)})), TRUE)"] if hidden else []
    if hidden_tags():
        parts.append(tag_sql())
    return " AND ".join(parts) or "TRUE"
