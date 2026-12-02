"""Export BE (backend k8s cluster) logs from a locally restored Elasticsearch into the events staging area.

The BE snapshot (F:/22-11-26/BE, ES 8.5.1 fs repo) must be restored into a local ES first -- see
LOG_ANALYSIS_REFERENCE.md section 7. Then:

    python db/ingest/be_export.py --es http://127.0.0.1:9200 --system 1064
    python db/ingest/ingest.py --system 1064 --build-only     # (or a full run)

Writes <staging>/events/be_<index>.parquet (default staging: <database folder>/<system>/staging) with source='be'. Documents are Filebeat records of two kinds:
  * Kubernetes container logs (/var/log/containers/*.log) -> host = k8s node, component = container,
    tag = namespace, file = namespace/pod, line_no = byte offset in the container log
  * host syslog / auth.log (type=syslog)                  -> host = syslog hostname, component = process,
    tag = 'syslog' | 'auth', pid from the syslog header; ts taken from the syslog line (not ingest time)
All timestamps are UTC.
"""
import argparse
import json
import re
import sys
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).parent))
from parsers import redact  # noqa: E402
from ingest import SCHEMAS  # noqa: E402

MAX_MSG = 32000
FIELDS = ["@timestamp", "message", "type", "stream", "log.file.path", "log.offset",
          "kubernetes.node.name", "kubernetes.namespace", "kubernetes.pod.name", "kubernetes.container.name"]

LVL = {"trace": "DEBUG", "debug": "DEBUG", "dbug": "DEBUG", "d": "DEBUG", "info": "INFO", "information": "INFO",
       "i": "INFO", "notice": "NOTICE", "warn": "WARNING", "warning": "WARNING", "w": "WARNING",
       "error": "ERROR", "err": "ERROR", "eror": "ERROR", "e": "ERROR", "critical": "CRITICAL",
       "crit": "CRITICAL", "alert": "CRITICAL", "fatal": "FATAL", "f": "FATAL", "panic": "FATAL",
       "emerg": "FATAL", "normal": "INFO"}
_LV = r"(DEBUG|INFO|NOTICE|WARNING|WARN|ERROR|CRITICAL|FATAL|debug|info|notice|warning|warn|error|critical|fatal)"
_TS = r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?"

_SYSLOG = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)) (\S+) ([^\s\[:]+)(?:\[(\d+)\])?: ?(.*)$", re.S)
_RABBIT = re.compile(rf"^{_TS} \[(\w+)\] (<[\d.]+>) (.*)$", re.S)
_PZ = re.compile(rf"^{_TS} \[{_LV}\] ((?:\[[^\]]*\] )*)([^\s:\[][^:]*?): ?(.*)$", re.S)
_TS_LV_LOGGER = re.compile(rf"^{_TS} {_LV} (\S+) (.*)$", re.S)                 # focus-server
_PYDEF = re.compile(rf"^{_TS} - (\S+) - {_LV} - (.*)$", re.S)                   # logging default fmt
_UVICORN = re.compile(rf"^{_LV}:\s+(.*)$", re.S)
_KLOG = re.compile(r"^([IWEF])\d{4} \d\d:\d\d:\d\d\.\d+\s+\d+ ([^\]]+)\] (.*)$", re.S)
_BRACKET = re.compile(rf"^\[{_LV}\] (.*)$", re.S)                                # coredns
_TELEGRAF = re.compile(rf"^{_TS} ([DIWE])! (?:\[([^\]]+)\] )?(.*)$", re.S)
_LOGFMT_LV = re.compile(r'\b(?:level|lvl|severity)=\"?(\w+)')
_LOGFMT_MSG = re.compile(r'\bmsg=(?:"((?:[^"\\]|\\.)*)"|(\S+))')
_INFLUX = re.compile(r"^[\w.-]+(?:,[^ ]+)? [^ ]+=[^ ]+ \d{19}$")
_CONT = re.compile(r"^(\s|Traceback \(|During handling of|The above exception|[\w.]+(Error|Exception|Exit|Interrupt|Warning)(:|$))")


def _lvl(x):
    return LVL.get(str(x).lower()) if x is not None else None


def _json_line(m):
    """-> (level, logger, thread, message, raw) for a JSON log line, or None."""
    try:
        d = json.loads(m)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    if "t" in d and "s" in d and "msg" in d:                        # mongod structured log
        attr = d.get("attr")
        msg = d["msg"] + (" " + json.dumps(attr, separators=(",", ":"))[:2000] if attr else "")
        return _lvl(d["s"][:1]), d.get("c"), d.get("ctx"), msg, None
    if "reason" in d and "type" in d and ("involvedObject" in d or "kind" in d):   # k8s event (event-exporter)
        o = d.get("involvedObject") or d
        msg = f"{o.get('kind')}/{o.get('namespace', '')}/{o.get('name')} {d['reason']}: {d.get('message', '')}"
        try:
            if int(d.get("count") or 1) > 1:
                msg += f" (x{d['count']})"
        except ValueError:
            pass
        return _lvl(d.get("type")), "k8s-event", d.get("component"), msg, m
    nested = d["log"].get("level") if isinstance(d.get("log"), dict) else None
    level = d.get("level") or d.get("log.level") or d.get("severity") or nested
    logger = d.get("appId") or d.get("logger") or d.get("log.logger") or d.get("module") or d.get("component")
    msg = d.get("message") or d.get("msg") or d.get("error") or ""
    if not isinstance(msg, str):
        msg = json.dumps(msg, separators=(",", ":"))
    if isinstance(level, (int, float)):                               # pino/bunyan numeric levels
        level = {10: "trace", 20: "debug", 30: "info", 40: "warn", 50: "error", 60: "fatal"}.get(int(level))
    return _lvl(level), logger if isinstance(logger, str) else None, None, msg, m


def classify(m):
    """-> (level, logger, thread, message, raw_json) for one log line."""
    if m.startswith("{"):
        r = _json_line(m)
        if r:
            return r
    if (x := _RABBIT.match(m)):
        return _lvl(x[1]), "rabbitmq", x[2], x[3], None
    if (x := _PZ.match(m)):
        th = x[2].strip()
        return _lvl(x[1]), x[3], th[1:-1].replace("] [", " ") if th else None, x[4], None
    if (x := _TELEGRAF.match(m)):
        return _lvl(x[1]), x[2], None, x[3], None
    if (x := _TS_LV_LOGGER.match(m)):
        return _lvl(x[1]), x[2], None, x[3], None
    if (x := _PYDEF.match(m)):
        return _lvl(x[2]), x[1], None, x[3], None
    if (x := _UVICORN.match(m)):
        return _lvl(x[1]), "uvicorn", None, x[2], None
    if (x := _KLOG.match(m)):
        return _lvl(x[1]), x[2], None, x[3], None
    if (x := _BRACKET.match(m)):
        return _lvl(x[1]), None, None, x[2], None
    if _INFLUX.match(m):
        return None, "influx-metric", None, m, None
    if (x := _LOGFMT_LV.search(m)):
        y = _LOGFMT_MSG.search(m)
        return _lvl(x[1]), None, None, (y[1] or y[2]) if y else m, m if y else None
    return None, None, None, m, None


def _get(url, body=None, method=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read())


def _iter_docs(es, index):
    pit = _get(f"{es}/{index}/_pit?keep_alive=5m", method="POST")["id"]
    after = None
    try:
        while True:
            body = {"size": 10000, "_source": FIELDS, "pit": {"id": pit, "keep_alive": "5m"},
                    "sort": [{"_shard_doc": "asc"}], "track_total_hits": False}
            if after:
                body["search_after"] = after
            r = _get(f"{es}/_search", body)
            hits = r["hits"]["hits"]
            if not hits:
                return
            pit = r.get("pit_id", pit)
            for h in hits:
                yield h["_source"]
            after = hits[-1]["sort"]
    finally:
        try:
            _get(f"{es}/_pit", {"id": pit}, method="DELETE")
        except Exception:
            pass


def _utc_naive(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def export_index(es, index, out_dir, system):
    t0 = time.time()
    raw = []
    for s in _iter_docs(es, index):
        k = s.get("kubernetes") or {}
        lf = (s.get("log") or {})
        raw.append((s.get("@timestamp"), s.get("message") or "", s.get("type"), s.get("stream"),
                    (lf.get("file") or {}).get("path"), lf.get("offset"),
                    (k.get("node") or {}).get("name"), k.get("namespace"),
                    (k.get("pod") or {}).get("name"), k.get("container", {}).get("name")))
    # file order lets us glue traceback lines back onto their record
    raw.sort(key=lambda r: (r[4] or "", r[5] or 0))

    schema = SCHEMAS["events"]
    rows = []
    prev = None
    for ts_s, msg, typ, stream, path, off, node, ns, pod, cont in raw:
        msg = msg.rstrip("\n")
        if typ == "syslog" or (path or "").startswith("/var/log/") and not (path or "").startswith("/var/log/containers"):
            x = _SYSLOG.match(msg)
            if x:
                ts = _utc_naive(x[1])
                host, comp, pid, inner = x[2], x[3], int(x[4]) if x[4] else None, x[5]
            else:
                ts, host, comp, pid, inner = _utc_naive(ts_s), node, "syslog", None, msg
            level, logger, thread, text, rawj = classify(inner)
            tag = "auth" if path and path.endswith("auth.log") else "syslog"
            extra = None
            file = path
        else:
            ts = _utc_naive(ts_s)
            if prev is not None and prev["file"] == f"{ns}/{pod}" and _CONT.match(msg) \
                    and abs((ts - prev["ts"]).total_seconds()) < 5:
                if len(prev["message"]) < MAX_MSG:
                    prev["message"] = (prev["message"] + "\n" + redact(msg))[:MAX_MSG]
                continue
            host, comp, pid, tag, file = node, cont, None, ns, f"{ns}/{pod}"
            level, logger, thread, text, rawj = classify(msg)
            ex = {"pod": pod, "stream": stream}
            if rawj and rawj != text:
                ex["raw"] = redact(rawj)[:4000]
            extra = json.dumps(ex, separators=(",", ":"))
        prev = {"system": system, "source": "be", "host": host, "component": comp, "file": file, "line_no": off,
                "ts": ts, "tz": "UTC", "level": level, "thread": thread, "logger": logger,
                "message": redact(text)[:MAX_MSG], "tag": tag, "pid": pid, "repeat_count": None,
                "ts_inferred": False, "extra": extra}
        rows.append(prev)

    out = Path(out_dir) / f"be_{system}_{index}.parquet"     # index names repeat across systems
    tmp = out.with_suffix(".tmp")
    tbl = pa.table({k: pa.array([r[k] for r in rows], type=schema.field(k).type) for k in schema.names}, schema=schema)
    pq.write_table(tbl, tmp, compression="zstd")
    tmp.replace(out)
    return index, len(raw), len(rows), round(time.time() - t0, 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--es", default="http://127.0.0.1:9200")
    ap.add_argument("--staging", default=None, help="default: <[database] folder in config.toml>/<system>/staging")
    ap.add_argument("--system", required=True, help="system number these BE logs belong to, e.g. 1064")
    ap.add_argument("--pattern", default="logstash-logs-*")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    if a.staging:
        staging = Path(a.staging)
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import ingest
        staging = ingest.SYSTEMS_DIR / a.system / "staging"
    out_dir = staging / "events"
    out_dir.mkdir(parents=True, exist_ok=True)
    idx = sorted(i["index"] for i in _get(f"{a.es}/_cat/indices/{a.pattern}?format=json"))
    print(f"{len(idx)} indices: {idx[0]} .. {idx[-1]}", flush=True)
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        for f in as_completed([ex.submit(export_index, a.es, i, out_dir, a.system) for i in idx]):
            i, n_docs, n_rows, secs = f.result()
            print(f"{i}: {n_docs:,} docs -> {n_rows:,} events ({secs}s)", flush=True)


if __name__ == "__main__":
    main()
