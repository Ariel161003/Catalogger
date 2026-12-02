"""Line parsers for every log format in the dataset.

Every parser is a generator taking (lines, ctx) and yielding dicts for one
target table. `lines` yields raw text lines (no trailing newline required).
`ctx` carries source/host/file metadata.

Timestamps: each row has `ts` (naive datetime) and `tz` (an IANA name or
'UTC'). Conversion to UTC is done later in DuckDB so the tz rules live in one
place and can be changed without re-parsing.
"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime, timedelta

MAX_MSG = 32_000          # cap for joined multi-line messages
EDGE_TZ = "Asia/Jerusalem"  # edge machines log local time (confirmed by prp2 info.json)

# ---------------------------------------------------------------- redaction
_CRED_URL = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^:/\s@]+:)[^@\s]+@", re.I)
_CRED_KV = re.compile(r"(\b(?:password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*)(\S+)", re.I)


def redact(s: str) -> str:
    if "://" in s:
        s = _CRED_URL.sub(r"\1***@", s)
    if "ass" in s or "ecret" in s or "oken" in s or "pwd" in s or "key" in s:
        s = _CRED_KV.sub(r"\1***", s)
    return s


def _ev(ctx, line_no, ts, tz, level=None, thread=None, logger=None, message="",
        tag=None, pid=None, repeat_count=None, ts_inferred=False, extra=None):
    return {
        "source": ctx["source"], "host": ctx["host"], "component": ctx["component"],
        "file": ctx["file"], "line_no": line_no, "ts": ts, "tz": tz,
        "level": level, "thread": thread, "logger": logger,
        "message": message, "tag": tag, "pid": pid,
        "repeat_count": repeat_count, "ts_inferred": ts_inferred,
        "extra": extra,
    }


class _Acc:
    """Accumulates a multi-line event, then emits it when the next one starts."""
    __slots__ = ("cur", "parts", "size")

    def __init__(self):
        self.cur = None
        self.parts = []
        self.size = 0

    def start(self, ev, first_msg):
        out = self.flush()
        self.cur = ev
        self.parts = [first_msg]
        self.size = len(first_msg)
        return out

    def add(self, text):
        if self.cur is None or self.size > MAX_MSG:
            return False
        self.parts.append(text)
        self.size += len(text) + 1
        return True

    def flush(self):
        if self.cur is None:
            return None
        ev = self.cur
        msg = "\n".join(self.parts) if len(self.parts) > 1 else self.parts[0]
        ev["message"] = redact(msg[:MAX_MSG])
        self.cur = None
        self.parts = []
        return ev


LEVELS = {"DEBUG", "INFO", "WARNING", "WARN", "ERROR", "CRITICAL", "FATAL", "TRACE", "NOTICE"}

# ------------------------------------------------- Prisma python ("pz") logs
# 2026-11-22 00:00:02,358 [DEBUG] [MainThread] pz.collector: stream
# 2026-11-21 13:16:56,941 [DEBUG] supervisor: process externalizer facilityState running
_PZ = re.compile(
    r"(\d{4})-(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d),(\d{3}) \[([A-Z]+)\] "
    r"(?:\[([^\]]*)\] )?([^\s:\[][^:]*?): ?(.*)"
)
_PZ_START = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \[")
# nginx error log (backoffice_v2_nginx_error.log, classified as pz): naive local time like the other edge logs
# 2026/11/25 10:10:51 [error] 6112#16652: *92 upstream timed out ...
_NGX_ERR = re.compile(r"(\d{4})/(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d) \[(\w+)\] (\d+)#(\d+): ?(.*)")
_NGX_LVL = {"warn": "WARNING", "crit": "CRITICAL", "emerg": "FATAL"}
# fragments of plain python logging that leak into supervisor stdout capture
_PYBASIC = re.compile(r"(DEBUG|INFO|WARNING|ERROR|CRITICAL):([\w.\-]+):(.*)")
_SUP_SPLIT = re.compile(
    r"(?=\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \[)|(?=(?:DEBUG|INFO|WARNING|ERROR|CRITICAL):[\w.\-]+:)"
)


def _pz_ts(m):
    return datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), int(m[6]), int(m[7]) * 1000)


def parse_pz(lines, ctx):
    acc = _Acc()
    split_mode = ctx.get("split_embedded", False)
    last_ts = None
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        pieces = _SUP_SPLIT.split(line) if split_mode else (line,)
        for piece in pieces:
            if not piece:
                continue
            if piece[:2] == "20" and _PZ_START.match(piece):
                m = _PZ.match(piece)
                if m:
                    ts = _pz_ts(m)
                    last_ts = ts
                    echo = "stdout-echo" if split_mode and m[10] != "supervisor" else None
                    out = acc.start(_ev(ctx, n, ts, EDGE_TZ, level=m[8], thread=m[9], logger=m[10], extra=echo), m[11])
                    if out:
                        yield out
                    continue
            if piece[:2] == "20" and (g := _NGX_ERR.match(piece)):
                ts = datetime(int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))
                last_ts = ts
                out = acc.start(_ev(ctx, n, ts, EDGE_TZ, level=_NGX_LVL.get(g[7], g[7].upper()), thread=g[9],
                                    logger="nginx", pid=int(g[8])), g[10])
                if out:
                    yield out
                continue
            if split_mode:
                b = _PYBASIC.match(piece)
                if b and last_ts is not None:
                    # child stdout echoed into supervisor log; duplicates the component's own log file
                    out = acc.start(_ev(ctx, n, last_ts, EDGE_TZ, level=b[1], logger=b[2],
                                        ts_inferred=True, extra="stdout-echo"), b[3])
                    if out:
                        yield out
                    continue
            if not acc.add(piece):
                # orphan text before any timestamp: keep it, timestamp unknown
                if acc.cur is None and piece.strip():
                    out = acc.start(_ev(ctx, n, last_ts, EDGE_TZ, level=None, ts_inferred=True), piece)
                    if out:
                        yield out
    out = acc.flush()
    if out:
        yield out


# ------------------------------------------------- Windows time service debug log
# prisma_logs/w32tm_<ver>.log, written by w32time as UTF-16LE (no BOM; ingest.open_text detects it):
# 155371 12:36:32.6265562s - ReadConfig: Found provider 'NtpClient':
# The number is the day since 1601-01-01 and the time is UTC: the last line of a file matches the file's
# modification time to the millisecond, minus the local UTC offset.
_W32TM = re.compile(r"(\d{5,6}) (\d\d):(\d\d):(\d\d)\.(\d{1,7})s - ?(.*)")
_W32TM_LOGGER = re.compile(r"([A-Za-z][\w]*)(?: \([^)]*\))?:(?:\s|$)")
_W32TM_EPOCH = datetime(1601, 1, 1)


def parse_w32tm(lines, ctx):
    acc = _Acc()
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        m = _W32TM.match(line) if line[:1].isdigit() else None
        if m:
            frac = (m[5] + "000000")[:6]
            ts = _W32TM_EPOCH + timedelta(days=int(m[1]), hours=int(m[2]), minutes=int(m[3]), seconds=int(m[4]),
                                          microseconds=int(frac))
            lg = _W32TM_LOGGER.match(m[6])
            out = acc.start(_ev(ctx, n, ts, "UTC", logger=lg[1] if lg else None), m[6])
            if out:
                yield out
        elif not acc.add(line) and line.strip():
            out = acc.start(_ev(ctx, n, None, "UTC", ts_inferred=True), line)
            if out:
                yield out
    out = acc.flush()
    if out:
        yield out


# ----------------------------------------------- preprocessor (C++) logs
# 21/11/26 13:57:08.083 <INFO> [tid=7676] (DataChunksPublisher.cpp:99) msg
# NB: pplib pads milliseconds to 2 digits only (".05" == 5 ms), so accept 1-3 digits as an integer ms value.
_PRE = re.compile(r"(\d\d)/(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d)\.(\d{1,3}) <(\w+)> \[tid=(\d+)\] \(([^)]*)\) ?(.*)")


def parse_preprocessor(lines, ctx):
    acc = _Acc()
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        m = _PRE.match(line)
        if m:
            ts = datetime(2000 + int(m[3]), int(m[2]), int(m[1]), int(m[4]), int(m[5]), int(m[6]), int(m[7]) * 1000)
            out = acc.start(_ev(ctx, n, ts, EDGE_TZ, level=m[8].upper(), thread=m[9], logger=m[10]), m[11])
            if out:
                yield out
        elif not acc.add(line) and line.strip():
            out = acc.start(_ev(ctx, n, None, EDGE_TZ, ts_inferred=True), line)
            if out:
                yield out
    out = acc.flush()
    if out:
        yield out


# ------------------------------------------------------------- rabbit.log
# 2026-11-21 08:21:30.010000+02:00 [debug] <0.27120.436> msg
_RAB = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)([+-]\d\d):(\d\d) \[(\w+)\] <([^>]*)> ?(.*)")


def parse_rabbit(lines, ctx):
    acc = _Acc()
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        m = _RAB.match(line)
        if m:
            ts = datetime.fromisoformat(m[1])
            off = int(m[2]) * 60 + (int(m[3]) if m[2][0] != "-" else -int(m[3]))
            ts = ts - timedelta(minutes=off)
            out = acc.start(_ev(ctx, n, ts, "UTC", level=m[4].upper(), thread=m[5], logger="rabbitmq"), m[6])
            if out:
                yield out
        elif not acc.add(line) and line.strip():
            out = acc.start(_ev(ctx, n, None, "UTC", ts_inferred=True), line)
            if out:
                yield out
    out = acc.flush()
    if out:
        yield out


# ------------------------------------------------------------ telegraf.log
# 2026-11-22T10:40:18Z D! [aggregators.basicstats] msg
_TEL = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)Z ([DIWE])! (?:\[([^\]]*)\] )?(.*)")
_TEL_LVL = {"D": "DEBUG", "I": "INFO", "W": "WARNING", "E": "ERROR"}


def parse_telegraf(lines, ctx):
    acc = _Acc()
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        m = _TEL.match(line)
        if m:
            out = acc.start(_ev(ctx, n, datetime.fromisoformat(m[1]), "UTC",
                                level=_TEL_LVL[m[2]], logger=m[3]), m[4])
            if out:
                yield out
        elif not acc.add(line) and line.strip():
            out = acc.start(_ev(ctx, n, None, "UTC", ts_inferred=True), line)
            if out:
                yield out
    out = acc.flush()
    if out:
        yield out


# --------------------------------------------------------------- mongod.log
_MONGO_LVL = {"F": "FATAL", "E": "ERROR", "W": "WARNING", "I": "INFO", "D1": "DEBUG", "D2": "DEBUG",
              "D3": "DEBUG", "D4": "DEBUG", "D5": "DEBUG", "D": "DEBUG"}


def parse_mongod(lines, ctx):
    for n, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line:
            continue
        try:
            j = json.loads(line)
            ts = datetime.fromisoformat(j["t"]["$date"])
            ts = (ts - ts.utcoffset()).replace(tzinfo=None)
            msg = j.get("msg", "")
            attr = j.get("attr")
            yield _ev(ctx, n, ts, "UTC", level=_MONGO_LVL.get(j.get("s"), j.get("s")), thread=j.get("ctx"),
                      logger=j.get("c"), tag=str(j.get("id")) if j.get("id") is not None else None,
                      message=redact(msg),
                      extra=redact(json.dumps(attr)[:MAX_MSG]) if attr else None)
        except Exception:
            yield _ev(ctx, n, None, "UTC", message=redact(line[:MAX_MSG]), ts_inferred=True)


# ----------------------------------------------- HTTP access logs (nginx, rabbit mgmt)
# 127.0.0.1 - - [15/Nov/2026:00:00:40 +0200] "GET /api/x HTTP/2.0" 200 62 "ref" "ua"
_ACC = re.compile(
    r'(\S+) \S+ (\S+) \[(\d\d)/(\w{3})/(\d{4}):(\d\d):(\d\d):(\d\d) ([+-])(\d\d)(\d\d)\] '
    r'"(?:(\S+) (\S+)(?: (\S+))?|[^"]*)" (\d{3}) (\d+|-)(?: "([^"]*)" "([^"]*)")?'
)
MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def parse_access(lines, ctx):
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        m = _ACC.match(line)
        if not m:
            continue
        ts = datetime(int(m[5]), MONTHS[m[4]], int(m[3]), int(m[6]), int(m[7]), int(m[8]))
        off = (int(m[10]) * 60 + int(m[11])) * (1 if m[9] == "+" else -1)
        yield {
            "source": ctx["source"], "host": ctx["host"], "component": ctx["component"],
            "file": ctx["file"], "line_no": n, "ts": ts - timedelta(minutes=off), "tz": "UTC",
            "client_ip": m[1], "user": None if m[2] == "-" else m[2],
            "method": m[12], "path": redact(m[13]) if m[13] else None, "protocol": m[14],
            "status": int(m[15]), "bytes": None if m[16] == "-" else int(m[16]),
            "referer": m[17] or None, "user_agent": m[18] or None,
        }


# --------------------------------------------- Windows event viewer CSV exports
def parse_winevents(lines, ctx):
    rdr = csv.DictReader(lines)
    for n, r in enumerate(rdr, 1):
        tc = r.get("TimeCreated") or ""
        try:
            ts = datetime.strptime(tc, "%m/%d/%Y %I:%M:%S %p")
        except ValueError:
            ts = None

        def _i(k):
            v = r.get(k)
            try:
                return int(v) if v not in (None, "") else None
            except ValueError:
                return None

        yield {
            "source": ctx["source"], "host": r.get("MachineName") or ctx["host"],
            "component": ctx["component"], "file": ctx["file"], "line_no": n,
            "ts": ts, "tz": EDGE_TZ,
            "level": r.get("LevelDisplayName") or r.get("Level"),
            "event_id": _i("Id"), "record_id": _i("RecordId"),
            "provider": r.get("ProviderName"), "log_name": r.get("LogName"),
            "message": redact((r.get("Message") or "")[:MAX_MSG]),
        }


# ------------------------------------------------- Juniper switch (PuTTY capture)
# Nov 21 06:00:03  pele phone-home[15838]: PHCD_CULR_EASY_PERFORM_ERR: curl...
# Nov  5 12:47:39  pele last message repeated 11 times
_PUTTY_HDR = re.compile(r"=~=~.*PuTTY log (\d{4})\.(\d\d)\.(\d\d) (\d\d):(\d\d):(\d\d)")
_PAGER = re.compile(r"^(?:---\(more[^)]*\)---\s*)+")
_JUN = re.compile(r"([A-Z][a-z]{2}) +(\d{1,2}) (\d\d):(\d\d):(\d\d) +(\S+) (.*)")
_JUN_PROC = re.compile(r"([^\s\[:]+)(?:\[(\d+)\])?: ?(.*)")
_JUN_TAG = re.compile(r"([A-Z][A-Z0-9_]{3,}): ?(.*)")
_REPEAT = re.compile(r"last message repeated (\d+) times")
_PROMPT = re.compile(r"^\S+@(\S+?)[>%#] ?(.*)")
# command output kept from the capture (besides "show log messages"):
#   show system uptime         ->  "System booted: 2026-09-14 07:12:31 IDT (9w6d 06:21 ago)", "Current time: ..."
#   show chassis routing-engine ->  "Start time   2026-09-14 07:11:58 IDT", "Last reboot reason   0x1:power cycle/failure"
_JDATE = r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?: ([A-Z]{2,5}))?"
_UP_BOOTED = re.compile(r"^\s*System booted:\s*" + _JDATE + r"(?:\s*\(([^)]*)\))?")
_UP_NOW = re.compile(r"^\s*Current time:\s*" + _JDATE)
_RE_START = re.compile(r"^\s*Start time\s+" + _JDATE)
_RE_REASON = re.compile(r"^\s*Last reboot reason\s+(.+?)\s*$")


def _jdate(s, tz_abbr, ctx):
    """A date printed by the switch: in its own clock, so the switch's clock correction applies as for its syslog."""
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S"), ("UTC" if tz_abbr in ("UTC", "GMT") else ctx["switch_tz"])


def parse_juniper(lines, ctx):
    cap_year, cap_month = None, None
    session = 0
    dump = 0
    prev = None  # (process, pid, tag, message) of the previous real message
    cmd, cmd_host = "", None   # the command whose output follows, and the switch name from its prompt
    re_start = None            # "Start time" of the routing engine, waiting for its "Last reboot reason"
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        h = _PUTTY_HDR.search(line)
        if h:
            cap_year, cap_month = int(h[1]), int(h[2])
            session += 1
            continue
        line = _PAGER.sub("", line).replace("\x07", "")
        pr = _PROMPT.match(line)
        if pr:
            dump += 1
            prev = None
            cmd, cmd_host, re_start = pr[2].strip().lower(), pr[1], None
            continue
        # ---- boot time / reboot reason / switch clock from "show system uptime" and "show chassis routing-engine"
        if cmd_host and cmd.startswith("sh") and ("uptime" in cmd or "routing-engine" in cmd):
            sctx = ctx | {"host": cmd_host}
            extra = json.dumps({"session": session, "dump": dump, "command": cmd})
            if (u := _UP_BOOTED.match(line)):
                ts, tz = _jdate(u[1], u[2], ctx)
                yield _ev(sctx, n, ts, tz, level="INFO", logger="show system uptime", tag="SWITCH_BOOTED",
                          message=f"System booted: {u[1]}{' ' + u[2] if u[2] else ''}{f' ({u[3]})' if u[3] else ''}",
                          repeat_count=1, extra=extra)
                continue
            if (u := _UP_NOW.match(line)):
                ts, tz = _jdate(u[1], u[2], ctx)
                yield _ev(sctx, n, ts, tz, level="INFO", logger="show system uptime", tag="SWITCH_CLOCK",
                          message=f"Switch clock read: {u[1]}{' ' + u[2] if u[2] else ''}", repeat_count=1, extra=extra)
                continue
            if (u := _RE_START.match(line)):
                re_start = _jdate(u[1], u[2], ctx) + (f"{u[1]}{' ' + u[2] if u[2] else ''}",)
                continue
            if (u := _RE_REASON.match(line)) and re_start:
                ts, tz, shown = re_start
                yield _ev(sctx, n, ts, tz, level="INFO", logger="show chassis routing-engine", tag="SWITCH_BOOTED",
                          message=f"Routing engine started: {shown}; last reboot reason: {u[1]}", repeat_count=1, extra=extra)
                re_start = None
                continue
        m = _JUN.match(line)
        if not m or m[1] not in MONTHS:
            continue
        mon = MONTHS[m[1]]
        year = cap_year or 2026
        if cap_month and mon > cap_month:
            year -= 1
        ts = datetime(year, mon, int(m[2]), int(m[3]), int(m[4]), int(m[5]))
        host, rest = m[6], m[7]
        r = _REPEAT.match(rest)
        # the command whose output this line is ("show log messages" = the live log; "show log messages.0.gz" =
        # an older, rotated file): the clock correction only trusts the live log's last line
        extra = json.dumps({"session": session, "dump": dump, "command": cmd})
        if r:
            p = prev or (None, None, None, None, None)
            yield _ev(ctx | {"host": host}, n, ts, ctx["switch_tz"], level=p[4], logger=p[0], pid=p[1],
                      tag=p[2], message=p[3] or rest, repeat_count=int(r[1]), extra=extra)
            continue
        pm = _JUN_PROC.match(rest)
        proc, pid, msg = (pm[1], int(pm[2]) if pm[2] else None, pm[3]) if pm else (None, None, rest)
        tm = _JUN_TAG.match(msg)
        tag = tm[1] if tm else None
        level = None
        if tag:
            if tag.endswith(("_ERR", "_ERROR", "FAIL", "FAILED")) or "_ERR_" in tag:
                level = "ERROR"
            elif "WARN" in tag:
                level = "WARNING"
        prev = (proc, pid, tag, redact(msg), level)
        yield _ev(ctx | {"host": host}, n, ts, ctx["switch_tz"], level=level, logger=proc, pid=pid,
                  tag=tag, message=prev[3], repeat_count=1, extra=extra)


PARSERS = {
    "pz": parse_pz,
    "preprocessor": parse_preprocessor,
    "rabbit": parse_rabbit,
    "telegraf": parse_telegraf,
    "mongod": parse_mongod,
    "access": parse_access,
    "winevents": parse_winevents,
    "juniper": parse_juniper,
    "w32tm": parse_w32tm,
}

TABLE_OF = {
    "pz": "events", "preprocessor": "events", "rabbit": "events", "telegraf": "events",
    "mongod": "events", "juniper": "events", "w32tm": "events",
    "access": "http_access", "winevents": "win_events",
}
