"""Build the log-analysis DuckDB database.

Stage 1 (parallel): every log file / zip member is parsed by one worker into
Parquet files under <staging>/<table>/.
Stage 2: DuckDB loads the Parquet into tables, normalises timestamps to UTC,
and loads the side data (alerts CSV, prp2 recording metadata, config files).

Usage:
    python db/ingest/ingest.py --root <site-day folder> [--workers 16] [--only ana,int,switch,be] [--from D --to D]
BE Elasticsearch snapshot folders are read through a private, temporary Elasticsearch (be_snapshot.py).
    python db/ingest/ingest.py --build-only    # rebuild tables from the staging cache, no re-parse
    python db/ingest/ingest.py --sql-only      # only re-apply db/views.sql + db/derived.sql
Default DB: <[database] folder in config.toml>/<system>/logs.duckdb (staging next to it).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import socket
import sys
import tempfile
import time
import traceback
import zipfile
from dataclasses import dataclass, field
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
from parsers import EDGE_TZ, PARSERS, TABLE_OF, redact  # noqa: E402
import handover  # noqa: E402
import incremental  # noqa: E402

# ------------------------------------------------------------------ sources
EDGE_SOURCES = {
    # folder: (source label, fallback hostname). The real hostname is read from the zip itself
    # (system_config/<host>_effective_params.yaml), so other systems load under their own names.
    "Ana": ("ana", "analyzer-210-1064"),
    "Int": ("int", "prisma-210-1064"),
}
EFFECTIVE_PARAMS = re.compile(r"(?:^|/)system_config/([\w.-]+?)_effective_params\.ya?ml$")
SYSTEM_OF_HOST = re.compile(r"^(?:prisma|analyzer)-\d+-(\d+)$")   # prisma-210-1064 -> 1064
# an edge export: "extracted_logs_<from>_<to>" as .zip or as an unzipped folder, optionally prefixed with
# its machine ("Ana-extracted_logs_...", "INT_extracted_logs_...")
EXPORT_NAME = re.compile(r"extracted_logs", re.I)
EDGE_PREFIX = re.compile(r"^(ana(?:ly[sz]er)?|int(?:errogator)?)(?![a-z])[-_ .]*", re.I)
SWITCH_DIR = "SW-logs"

SCHEMAS = {
    "events": pa.schema([
        ("system", pa.string()), ("source", pa.string()), ("host", pa.string()), ("component", pa.string()),
        ("file", pa.string()), ("line_no", pa.int64()), ("ts", pa.timestamp("ms")), ("tz", pa.string()),
        ("level", pa.string()), ("thread", pa.string()), ("logger", pa.string()),
        ("message", pa.string()), ("tag", pa.string()), ("pid", pa.int64()),
        ("repeat_count", pa.int32()), ("ts_inferred", pa.bool_()), ("extra", pa.string()),
    ]),
    "http_access": pa.schema([
        ("system", pa.string()), ("source", pa.string()), ("host", pa.string()), ("component", pa.string()),
        ("file", pa.string()), ("line_no", pa.int64()), ("ts", pa.timestamp("ms")), ("tz", pa.string()),
        ("client_ip", pa.string()), ("user", pa.string()), ("method", pa.string()), ("path", pa.string()),
        ("protocol", pa.string()), ("status", pa.int32()), ("bytes", pa.int64()),
        ("referer", pa.string()), ("user_agent", pa.string()),
    ]),
    "win_events": pa.schema([
        ("system", pa.string()), ("source", pa.string()), ("host", pa.string()), ("component", pa.string()),
        ("file", pa.string()), ("line_no", pa.int64()), ("ts", pa.timestamp("ms")), ("tz", pa.string()),
        ("level", pa.string()), ("event_id", pa.int64()), ("record_id", pa.int64()),
        ("provider", pa.string()), ("log_name", pa.string()), ("message", pa.string()),
    ]),
}

# version tag: "_11.63.11995" (current), also "11.36.10527" glued to the name or after a dot (older pz: collector11.36...)
_VER = re.compile(r"[_.]?(\d+\.\d+\.\d+)")
_DATE = re.compile(r"[._-]?\d{4}-\d\d-\d\d(?:_\d\d-\d\d-\d\d)?|[._-]?\d\d-\d\d-\d{4}")


def component_of(name: str) -> tuple[str, str | None]:
    """forwarder_analyser_11.63.11995.2026-11-19.log -> ('forwarder_analyser', '11.63.11995');
    older rotation names too: forwarder_11.36.10527.log.2026-01-27 -> ('forwarder', '11.36.10527')"""
    base = name.rsplit("/", 1)[-1]
    ver = _VER.search(base)
    c = _VER.sub("", base)
    c = re.sub(r"\.log(\.\d+)?$", "", c)
    c = _DATE.sub("", c)
    c = re.sub(r"\.log$", "", c)          # "<name>.log.<date>": the date came after .log
    c = c.strip("._-")
    return c or base, ver[1] if ver else None


_NAME_DATE = re.compile(r"(?<!\d)(?:(\d{4})[-_](\d\d)[-_](\d\d)|(\d\d)-(\d\d)-(\d{4}))(?!\d)")


def name_date(member: str):
    """The date in a log file's path (YYYY-MM-DD, YYYY_MM_DD, DD-MM-YYYY), the last one; None if none."""
    import datetime as dt
    for m in reversed(list(_NAME_DATE.finditer(member))):
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3])) if m[1] else dt.date(int(m[6]), int(m[5]), int(m[4]))
        except ValueError:
            continue
    return None


def classify(member: str):
    """Return (parser_kind, component, opts) or ('config', ..) or ('skip', reason)."""
    m = member.replace("\\", "/")
    low = m.lower()
    base = low.rsplit("/", 1)[-1]
    if m.endswith("/"):
        return ("skip", "dir", {})
    if "/metrics/" in low or base.endswith(".zst"):
        return ("skip", "metrics", {})
    if low.startswith("event_viewer_logs/") and base.endswith(".csv"):
        return ("winevents", base[:-4], {})
    if low.startswith("system_config/") or "/autocfg_logs/" in low or base.endswith((".yaml", ".yml", ".json")):
        return ("config", None, {})
    if "rabbit_management.log/" in low or base.startswith("access.log"):
        return ("access", "rabbit_management", {})
    if "nginx_access" in base:
        return ("access", "backoffice_v2_nginx", {})
    if base.startswith("mongod"):
        return ("mongod", "mongod", {})
    if base.startswith("rabbit.log"):
        return ("rabbit", "rabbitmq", {})
    if base.startswith("telegraf"):
        return ("telegraf", "telegraf", {})
    if base.startswith("w32tm"):
        return ("w32tm", "w32tm", {})
    if base.startswith("supervisor"):
        return ("pz", "supervisor", {"split_embedded": True})
    if "/preprocessor/" in low or base.startswith("preprocessor"):
        return ("preprocessor", "preprocessor", {})
    if "/deployment/command_logs/" in low:      # one small output file per install step
        return ("config", None, {})
    if "/deployment/" in low and base.startswith("deployment"):
        return ("pz", "deployment", {})
    if base == "log_extraction.log":
        return ("pz", "log_extraction", {})
    if low.startswith("prisma_logs/") and (".log" in base):
        c, _ = component_of(base)
        return ("pz", c, {})
    return ("skip", "unknown", {})


# ------------------------------------------------------------------ worker
def _sniff_encoding(head: bytes) -> str:
    """UTF-8 unless the file says otherwise: a BOM, or UTF-16 without one (Windows tools such as w32tm write
    UTF-16LE with no BOM: every second byte of ASCII text is NUL)."""
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if len(head) >= 4:
        odd, even = head[1::2], head[0::2]
        if odd.count(0) >= len(odd) * 0.9 and even.count(0) == 0:
            return "utf-16-le"
        if even.count(0) >= len(even) * 0.9 and odd.count(0) == 0:
            return "utf-16-be"
    return "utf-8"


def long_path(path: str) -> str:
    """Windows refuses paths over 260 characters unless they are given in its long-path form, with a
    backslash-backslash-question-mark prefix (pz install logs under deployment/command_logs/ have very long names)."""
    if os.name != "nt" or len(path) < 240 or path.startswith("\\\\?\\"):
        return path
    path = os.path.abspath(path)
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def open_text(zip_path: str | None, member: str | None, path: str | None):
    """-> (zipfile or None, text stream) for a log file on disk or inside a zip, with its encoding detected."""
    zf = None
    if zip_path:
        zf = zipfile.ZipFile(long_path(zip_path))
        raw = io.BufferedReader(zf.open(member))
    else:
        raw = open(long_path(path), "rb")
    enc = _sniff_encoding(raw.peek(64)[:64])
    return zf, io.TextIOWrapper(raw, encoding=enc, errors="replace", newline="")


def _open_lines(task):
    return open_text(task["zip"], task["member"], task["path"])


def run_task(task):
    t0 = time.time()
    kind = task["kind"]
    table = TABLE_OF[kind]
    schema = SCHEMAS[table]
    names = schema.names
    out_dir = Path(task["staging"]) / table
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{task['id']}.parquet"
    # own name per PC and process: two PCs may parse the same file at the same time
    tmp_path = out_path.with_name(f"{task['id']}.{socket.gethostname()}-{os.getpid()}.tmp")
    ctx = {"source": task["source"], "host": task["host"], "component": task["component"],
           "file": task["file"], "switch_tz": task.get("switch_tz", "UTC")} | task.get("opts", {})
    zf, fh = _open_lines(task)
    writer = None
    rows = 0
    cols = {k: [] for k in names}
    try:
        lines = fh if kind != "winevents" else fh  # csv module handles multi-line quoting itself
        system = task["system"]
        for rec in PARSERS[kind](lines, ctx):
            for k in names:
                cols[k].append(system if k == "system" else rec.get(k))
            rows += 1
            if len(cols["file"]) >= 200_000:
                batch = pa.record_batch([pa.array(cols[k], type=schema.field(k).type) for k in names], schema=schema)
                writer = writer or pq.ParquetWriter(tmp_path, schema, compression="zstd")
                writer.write_batch(batch)
                cols = {k: [] for k in names}
        if cols["file"] or writer is None:
            batch = pa.record_batch([pa.array(cols[k], type=schema.field(k).type) for k in names], schema=schema)
            writer = writer or pq.ParquetWriter(tmp_path, schema, compression="zstd")
            writer.write_batch(batch)
        writer.close()
        os.replace(tmp_path, out_path)
    finally:
        fh.close()
        if zf:
            zf.close()
    return {"id": task["id"], "table": table, "rows": rows, "secs": round(time.time() - t0, 1)}


# ------------------------------------------------------------------ database connection
def _total_ram_bytes() -> int | None:
    try:
        if os.name == "nt":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return int(m.ullTotalPhys)
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, AttributeError):
        return None


def open_db(path: Path, wait: bool = True):
    """Writable connection with a memory cap: a rebuild of ~90M lines otherwise takes as much RAM as it can
    (87 GB seen), which can starve the PC. Above the cap DuckDB spills to a temp folder on this PC's disk
    (never next to the database: that may be a network share).
    Servers on other PCs are asked to let go of the database first (handover.py): call handover.release(path)
    after closing it. wait=False: don't wait for another PC's load of this system."""
    def say(text):
        print(text, flush=True)
        progress("build", 0, text[0].upper() + text[1:])

    con = handover.connect(path, wait, say)
    share = float(_CFG.get("ingest", {}).get("memory_share", 0.5))
    ram = _total_ram_bytes()
    if ram:
        con.execute(f"SET memory_limit = '{max(2, int(ram * share / 2**30))}GB'")
    tmp = Path(tempfile.gettempdir()) / "catalogger-duckdb" / Path(path).parent.name
    tmp.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET temp_directory = '{tmp.as_posix()}'")
    return con


# ------------------------------------------------------------------ progress
def progress(stage: str, pct: float, label: str = "", **extra):
    """One machine-readable line per step: `@progress {"stage": ..., "pct": ..., ...}`.
    The web server reads these for the Data tab's progress bar and keeps them out of the log it shows."""
    print("@progress " + json.dumps({"stage": stage, "pct": round(pct, 1), "label": label, **extra}), flush=True)


# ------------------------------------------------------------------ planning
def tid(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


class Container:
    """One edge log export: a zip, or the same export already unzipped into a folder."""

    def __init__(self, path: Path):
        self.path = path
        self.is_zip = path.is_file()
        self._members = None
        self.prefix = ""          # wrapping folder inside the zip, e.g. "Ana-extracted_logs_X/"
        self.host = None          # from system_config/<host>_effective_params.yaml
        self.folder = self.source = None

    def members(self) -> list[tuple[str, int]]:
        """Member names relative to the export (prisma_logs/...), whatever folder the zip wraps them in."""
        if self._members is None:
            if self.is_zip:
                with zipfile.ZipFile(self.path) as zf:
                    infos = zf.infolist()
                    self.prefix = zip_prefix([i.filename for i in infos]) or ""
                    n = len(self.prefix)
                    self._members = [(i.filename[n:], i.file_size) for i in infos
                                     if i.filename.startswith(self.prefix) and len(i.filename) > n]
            else:
                self._members = [(f.relative_to(self.path).as_posix(), f.stat().st_size)
                                 for f in sorted(self.path.rglob("*")) if f.is_file()]
        return self._members

    raw = False

    def locate(self, member: str) -> tuple[str | None, str | None, str | None]:
        """Where a member's bytes are: (zip file, name inside it, None) or (None, None, file path)."""
        if self.is_zip:
            return str(self.path), self.zip_name(member), None
        return None, None, str(self.path / member)

    def mtime(self, member: str) -> float | None:
        """Modification time of a member's source, for containers whose files keep growing (raw log folders);
        None: a member never changes once exported."""
        return None

    def read(self, member: str) -> bytes:
        zp, inner, path = self.locate(member)
        if zp:
            with zipfile.ZipFile(long_path(zp)) as zf:
                return zf.read(inner)
        return Path(long_path(path)).read_bytes()

    def zip_name(self, member: str) -> str:
        """The name inside the zip of a member returned by members()."""
        self.members()
        return self.prefix + member

    @property
    def key(self) -> str:
        # "Ana-extracted_logs_X" (unzipped, anywhere) and "Ana/extracted_logs_X.zip" are the same export: same
        # key -> same staging file ids, so an export is never loaded twice
        stem = self.path.name[:-4] if self.is_zip else self.path.name
        return f"{self.folder}/{EDGE_PREFIX.sub('', stem)}.zip"

    def identify(self) -> bool:
        """Ana or Int? From the machine name in system_config (analyzer-... / prisma-...), else from the
        export's own name or its parent folder's name."""
        for name, _ in self.members():
            m = EFFECTIVE_PARAMS.search(name.replace("\\", "/"))
            if m:
                self.host = m[1]
                break
        hint = (self.host or "") + " " + self.path.name + " " + self.path.parent.name
        h = hint.lower()
        if self.host and self.host.lower().startswith("analyzer") or (not self.host and re.search(r"(^|[^a-z])ana", h)):
            self.folder, self.source = "Ana", "ana"
        elif self.host and self.host.lower().startswith("prisma") or (not self.host and re.search(r"(^|[^a-z])int", h)):
            self.folder, self.source = "Int", "int"
        return self.source is not None


# ------------------------------------------------------------------ raw log folders
# A raw log folder is a copy of an edge machine's own pz log folder, not an extracted_logs export: the log
# files sit directly in it (plus preprocessor/, rabbit_management.log/, ...), older days are in daily
# rotation zips (logs_from_<date>.zip, logs_from_<component>.<date>.zip), and there is no system_config/.
# Its files are read as if they were in an export's prisma_logs/, a rotation zip as the logs_from_<...>/
# folder an export unzips it into, so the same parsers and component names apply.
RAW_ZIP = re.compile(r"^logs_from_.+\.zip$", re.I)
# file names only pz writes (a switch capture such as 50.0.0.250.log never matches)
RAW_MARKER = re.compile(r"""^(?: supervisor(?:[-_.].*)?\.log.* | rabbit\.log.* | telegraf.*\.log.* | mongod\.log.*
                              | pz\..+\.log.* | logs_from_.+\.zip | [a-z][\w-]*?\d+\.\d+\.\d+.*\.log.* )$""", re.I | re.X)
RAW_MARKER_DIRS = {"preprocessor", "rabbit_management.log"}
# sub-folders that tell classify() what a file is; every other folder level (logs/, logs_from_<...>/, copies)
# is dropped from a raw folder's member names
RAW_KEEP_DIRS = {"preprocessor", "rabbit_management.log", "deployment", "command_logs", "autocfg_logs",
                 "metrics", "system_config", "event_viewer_logs"}
RAW_MIN_MARKERS = 3
# which machine a raw folder is, when its folder names don't say: services only one of them runs
INT_SERVICES = re.compile(r"^(?:preprocessor|f16|decimator|prp_recorder|peripherals|otdr[xy]_recorder|udp_forwarder_sender)", re.I)
ANA_SERVICES = re.compile(r"^(?:collector|externalizer|ml_algo|heatmap_recorder|udp_forwarder_receiver)", re.I)
HOST_IN_PATH = re.compile(r"(?:^|[^a-z0-9])(?:prisma|analyzer)-(\d+)-(\d+)(?![0-9])", re.I)
INT_WORD = re.compile(r"interrogator|(?:^|[^a-z])int(?:[^a-z]|$)", re.I)
ANA_WORD = re.compile(r"analy[sz]er|(?:^|[^a-z])ana(?:[^a-z]|$)", re.I)


def _is_raw_dir(d: Path) -> bool:
    """A folder holding pz log files directly (by their names; no file is opened)."""
    n = 0
    try:
        for e in os.scandir(d):
            if e.is_dir() and e.name.lower() in RAW_MARKER_DIRS or e.is_file() and RAW_MARKER.match(e.name):
                n += 1
                if n >= RAW_MIN_MARKERS:
                    return True
    except OSError:
        pass
    return False


class RawFolder(Container):
    """A raw log folder of one edge machine (see above). Members are named prisma_logs/<path in the folder>,
    and the members of a rotation zip prisma_logs/<zip path without .zip>/<name in the zip>."""
    raw = True

    def __init__(self, path: Path):
        super().__init__(path)
        self.is_zip = False
        self._loc: dict[str, tuple[str | None, str | None, str | None, float]] = {}

    def members(self) -> list[tuple[str, int]]:
        if self._members is not None:
            return self._members
        files, zips = [], []          # (path, size, mtime): os.scandir gets size and time with the listing

        def walk(d: Path):
            try:
                entries = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError as e:
                print(f"WARNING: {d} not readable ({e}); skipped", flush=True)
                return
            for e in entries:
                if e.is_dir():
                    walk(Path(e.path))
                elif e.is_file():
                    st = e.stat()
                    (zips if RAW_ZIP.match(e.name) else files).append((Path(e.path), st.st_size, st.st_mtime))
        walk(self.path)

        def listing(z):
            try:
                with zipfile.ZipFile(z[0]) as zf:
                    return [(i.filename, i.file_size) for i in zf.infolist() if not i.is_dir()]
            except (OSError, zipfile.BadZipFile) as e:
                print(f"WARNING: {z[0]} not readable as a zip ({e}); skipped", flush=True)
                return []
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(16) as ex:          # thousands of small zips on a share: list them in parallel
            listings = list(ex.map(listing, zips))
        # The same log is often there several times: a folder copied into itself (logs/ inside the log folder),
        # a day both as a loose file and in its logs_from_<...>.zip. Each file gets one name, whichever copy or
        # zip it came from (its file name, under the folders the classifier looks at), and one copy is read:
        # the newest of a live log (still growing), the largest of a dated one. The name is also the staging id,
        # so another copy of the same machine's folder loaded later doesn't add the same day again.
        best: dict[str, tuple] = {}
        cands = [(p.relative_to(self.path).parts[:-1], p.name, size, mt, (None, None, str(p)))
                 for p, size, mt in files]
        for (z, _, mt), names in zip(zips, listings):
            dirs = z.relative_to(self.path).parts[:-1]
            for name, size in names:
                parts = name.replace("\\", "/").split("/")
                cands.append((dirs + tuple(parts[:-1]), parts[-1], size, mt, (str(z), name, None)))
        dups = 0
        for dirs, name, size, mt, loc in cands:
            keep = [d for d in dirs if d.lower() in RAW_KEEP_DIRS]
            m = "prisma_logs/" + "/".join(keep + [name])
            rank = (size, mt) if name_date(name) else (mt, size)
            if m in best:
                dups += 1
                if rank <= best[m][0]:
                    continue
            best[m] = (rank, size, mt, loc)
        out = []
        for m in sorted(best):
            _, size, mt, loc = best[m]
            self._loc[m] = (*loc, mt)
            out.append((m, size))
        if dups:
            print(f"  {self.path.name}: {dups} duplicate copies of log files (same file in several places or "
                  f"zips) read once", flush=True)
        self._members = out
        return out

    def locate(self, member: str):
        self.members()
        return self._loc[member][:3]

    def mtime(self, member: str) -> float | None:
        self.members()
        return self._loc[member][3]

    def zip_name(self, member: str) -> str:
        return self.locate(member)[1]

    @property
    def key(self) -> str:
        # the same machine's folder copied again later (more days, another path) maps to the same staging files
        return f"{self.folder}/raw/{self.host or '?'}"

    def identify(self) -> bool:
        """Int or Ana: from the nearest folder name that says (logs interrogator, Ana, ...), else from the
        services in it. The machine name from a prisma-210-1051 / analyzer-210-1051 folder in the path."""
        side = None
        for part in [self.path.name] + [p.name for p in self.path.parents]:
            i, a = bool(INT_WORD.search(part)), bool(ANA_WORD.search(part))
            if i != a:
                side = "int" if i else "ana"
                break
        if side is None:
            names = [m.rsplit("/", 1)[-1] for m, _ in self.members()]
            ni = sum(1 for n in names if INT_SERVICES.match(n))
            na = sum(1 for n in names if ANA_SERVICES.match(n))
            side = "int" if ni > na else "ana" if na > ni else None
        if side is None:
            return False
        self.source, self.folder = side, "Int" if side == "int" else "Ana"
        h = HOST_IN_PATH.search(self.path.as_posix())
        if h:
            self.host = f"{'prisma' if side == 'int' else 'analyzer'}-{h[1]}-{h[2]}"
        return True


@dataclass
class Found:
    """Everything the loader recognised under a folder."""
    exports: list = field(default_factory=list)       # Container
    switch_logs: list = field(default_factory=list)   # Path (PuTTY captures)
    alerts: list = field(default_factory=list)        # Path (pulse alert CSV exports)
    hm: list = field(default_factory=list)            # Path (folders of prp2 recordings)
    be_snapshots: list = field(default_factory=list)  # Path (BE Elasticsearch snapshot repos: be_snapshot.py)
    skipped: list = field(default_factory=list)       # Path (not recognised)


def _is_export_dir(d: Path) -> bool:
    try:
        names = {p.name.lower() for p in d.iterdir()}
    except OSError:
        return False
    return "prisma_logs" in names and ("system_config" in names or "event_viewer_logs" in names)


_EXPORT_DIRS = ("prisma_logs/", "system_config/")


def zip_prefix(names: list[str]) -> str | None:
    """Where the export starts inside a zip: "" for an export zipped from inside its folder, "<folder>/" for one
    zipped with its folder around it (Ana-extracted_logs_X/prisma_logs/...); None if it is not an export."""
    tops = set()
    for n in names[:5000]:
        n = n.replace("\\", "/").lstrip("/")
        low = n.lower()
        if low.startswith(_EXPORT_DIRS):
            return ""
        top, _, rest = n.partition("/")
        if rest.lower().startswith(_EXPORT_DIRS):
            tops.add(top + "/")
    return tops.pop() if len(tops) == 1 else None


def _is_export_zip(f: Path) -> bool:
    try:
        with zipfile.ZipFile(f) as zf:
            return zip_prefix(zf.namelist()) is not None
    except (OSError, zipfile.BadZipFile):
        return False


def _is_putty_capture(f: Path) -> bool:
    try:
        with open(f, "rb") as fh:
            return b"PuTTY log" in fh.read(400)
    except OSError:
        return False


_PUTTY_START = re.compile(r"PuTTY log (\d{4})\.(\d\d)\.(\d\d) (\d\d:\d\d:\d\d)")


def switch_capture(p: Path) -> tuple[str, str, str | None]:
    """(file key, switch address, capture start 'YYYY-MM-DD HH:MM:SS' in the operator PC's time) of a PuTTY capture.
    The key holds the capture date, so captures of different days with the same file name (50.0.0.250) are
    different files, and the same capture loaded again (another copy, another path) is the same one."""
    start = None
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            if (h := _PUTTY_START.search(fh.readline())):
                start = f"{h[1]}-{h[2]}-{h[3]} {h[4]}"
    except OSError:
        pass
    addr = re.sub(r"\.(log|txt)$", "", p.name, flags=re.I)      # "50.0.0.250.log" / "50.0.0.250" -> 50.0.0.250
    key = f"{SWITCH_DIR}/{start[:10]}/{p.name}" if start else f"{SWITCH_DIR}/{p.name}"
    return key, addr, start


def discover(root: Path, max_depth: int = 6) -> Found:
    """Walk `root` (sub-folders too) and sort what is there by what it contains, not by its name:
    edge exports (zip or unzipped, any name), switch PuTTY captures, pulse alert CSVs, HM recordings,
    BE Elasticsearch snapshots. Exports are not descended into."""
    found = Found()
    seen_keys: dict[str, Container] = {}

    def walk(d: Path, depth: int):
        try:
            entries = sorted(d.iterdir())
        except OSError:
            found.skipped.append(d)
            return
        for p in entries:
            consider(p, depth)

    def consider(p: Path, depth: int):
        """What one folder or file is; folders that are nothing in particular are searched."""
        low = p.name.lower()
        if p.is_dir():
            if _is_export_dir(p):
                add_export(p)
            elif (p / "index.latest").exists() or any(p.glob("index-*")) and (p / "indices").is_dir():
                found.be_snapshots.append(p)
            elif low == "hm" or any(p.glob("*/*-info.json")) and any(p.glob("*/*.prp2")):
                found.hm.append(p)
            elif _is_raw_dir(p):              # a machine's own log folder: everything under it is that machine's
                add_export(p, raw=True)
            elif depth < max_depth:
                walk(p, depth + 1)
            else:
                found.skipped.append(p)
        elif low.endswith(".zip"):
            if _is_export_zip(p):
                add_export(p)
            else:
                found.skipped.append(p)
        elif low.endswith(".csv") and "alert" in low:
            found.alerts.append(p)
        elif _is_putty_capture(p):            # any name: 50.0.0.250, 50.0.0.250.log, ...
            found.switch_logs.append(p)
        else:
            found.skipped.append(p)

    def add_export(p: Path, raw: bool = False):
        c = RawFolder(p) if raw else Container(p)
        if not c.identify():
            what = "a raw edge log folder" if raw else "an edge export"
            print(f"WARNING: {p} looks like {what} but its machine (Ana / Int) is unknown (no 'interrogator' / "
                  f"'analyzer' in its path and no service that tells); skipped", flush=True)
            found.skipped.append(p)
            return
        prev = seen_keys.get(c.key)
        if prev is None or (c.is_zip and not prev.is_zip):     # same export zipped and unzipped: read it once
            seen_keys[c.key] = c
        elif c.raw:
            print(f"WARNING: {p} is a second raw log folder of {c.host or c.folder}; only {prev.path} is read", flush=True)

    # the chosen path itself may already be the thing: an unzipped export (prisma_logs/ + system_config/
    # directly inside), a BE snapshot, a recordings folder, or a single file (export zip, switch capture)
    if root.exists():
        consider(root, -1)
    found.exports = list(seen_keys.values())
    return found


def detect_system(found: Found, forced: str | None) -> str | None:
    """System number from the edge machine names (prisma-210-1115 -> 1115)."""
    if forced:
        return str(forced)
    systems = {}
    for c in found.exports:
        m = SYSTEM_OF_HOST.match(c.host or "")
        if m:
            systems.setdefault(m[1], []).append(c.path)
    if len(systems) > 1:
        detail = "; ".join(f"{s}: {', '.join(str(p) for p in ps)}" for s, ps in sorted(systems.items()))
        raise SystemExit(f"ERROR: this folder holds logs of several systems ({detail}). "
                         f"Load each system's folder separately, or pass --system.")
    return next(iter(systems), None)


def in_range(member: str, mtime: float | None, frm, to) -> bool:
    """--from / --to: a file dated in its name is in when that date is in the range; a file without a date (a live
    log, still being written) when it was written to on or after --from."""
    if frm is None and to is None:
        return True
    import datetime as dt
    d = name_date(member)
    if d is None:
        return mtime is None or frm is None or dt.date.fromtimestamp(mtime) >= frm
    return (frm is None or d >= frm) and (to is None or d <= to)


_HOST_MENTION = re.compile(rb"(?<![\w-])((prisma|analyzer)-\d+-(\d+))(?![\d])", re.I)


def host_mentions(c: Container, n_files: int = 30, head: int = 1_000_000):
    """Machine names (prisma-210-1058 / analyzer-210-1058) of this machine's own kind that its logs print, with how
    often: from the start of its smallest log files. Cached on the container."""
    from collections import Counter
    if getattr(c, "_mentions", None) is not None:
        return c._mentions
    want = b"prisma" if c.source == "int" else b"analyzer"
    names = Counter()
    logs = sorted(((m, s) for m, s in c.members() if classify(m)[0] not in ("skip", "config") and s), key=lambda x: x[1])
    for m, _ in logs[:n_files]:
        try:
            zp, inner, path = c.locate(m)
            if zp:
                with zipfile.ZipFile(long_path(zp)) as zf, zf.open(inner) as fh:
                    data = fh.read(head)
            else:
                with open(long_path(path), "rb") as fh:
                    data = fh.read(head)
        except (OSError, zipfile.BadZipFile, KeyError):
            continue
        for x in _HOST_MENTION.finditer(data):
            if x[2].lower() == want:          # the machine's own kind: an Int log names its Int first
                names[x[1].decode().lower()] += 1
    c._mentions = names
    return names


def suggest_system(found: Found):
    """For edge logs whose machine is unknown: the system their own lines mention most. -> (system, why) or None.
    Only a suggestion: the user confirms it."""
    from collections import Counter
    votes, names = Counter(), Counter()
    for c in found.exports:
        if c.host:
            continue
        for name, n in host_mentions(c).items():
            votes[name.rsplit("-", 1)[1]] += n
            names[name] += n
    if not votes:
        return None
    best, n = votes.most_common(1)[0]
    total = sum(votes.values())
    shown = ", ".join(f"{k} ({v:,}x)" for k, v in names.most_common(3))
    return best, f"{shown}; {100 * n // total}% of the mentions are system {best}"


def plan(found: Found, staging: Path, only: set[str], switch_tz: str, system: str, frm=None, to=None):
    tasks, configs, manifest = [], [], []
    for c in found.exports:
        if c.source not in only:
            continue
        # a raw folder whose path doesn't name the machine: prisma-<system> / analyzer-<system>
        host = c.host
        if not host and c.raw and system:     # the name its logs print for this system, else prisma-/analyzer-<system>
            kind = "prisma" if c.source == "int" else "analyzer"
            known = [n for n, _ in host_mentions(c).most_common() if n.endswith(f"-{system}")]
            host = known[0] if known else f"{kind}-{system}"
        host = host or EDGE_SOURCES[c.folder][1]
        source = c.source
        for member, size in c.members():
            kind, comp, opts = classify(member)
            if kind != "config" and not in_range(member, c.mtime(member), frm, to):
                continue
            manifest.append({"system": system, "source": source, "host": host, "container": str(c.path),
                             "file": member, "size": size, "kind": kind, "component": comp})
            if kind == "skip":
                continue
            if kind == "config":
                configs.append((system, source, host, c, member))
                continue
            zp, inner, path = c.locate(member)
            # id from source/host/export name/member (not the absolute path), so the same export read from
            # F:, from the share, or unzipped maps to the same staging file instead of being loaded twice
            tasks.append({"id": tid(source, host, c.key, member), "zip": zp, "member": inner, "path": path,
                          "kind": kind, "component": comp, "opts": opts,
                          "source": source, "host": host, "file": member, "system": system,
                          "staging": str(staging), "size": size, "mtime": c.mtime(member)})
    if "switch" in only:
        for p in found.switch_logs:
            key, ip, _ = switch_capture(p)
            manifest.append({"system": system, "source": "switch", "host": ip, "container": str(p.parent),
                             "file": p.name, "size": p.stat().st_size, "kind": "juniper", "component": "junos"})
            # switch names (AMI, RAM, ...) are not unique across systems, so the system is part of the id
            tasks.append({"id": tid("switch", system, ip, key), "zip": None, "system": system,
                          "member": None, "path": str(p), "kind": "juniper",
                          "component": "junos", "opts": {"mgmt_ip": ip}, "source": "switch", "host": ip,
                          "file": key, "staging": str(staging), "size": p.stat().st_size,
                          "switch_tz": switch_tz})
    # largest first, so the long tail finishes early
    tasks.sort(key=lambda t: -t["size"])
    return tasks, configs, manifest


def report(found: Found, root: Path):
    rel = lambda p: str(p.relative_to(root)) if p != root else "."
    for c in found.exports:
        kind = "raw log folder" if c.raw else "zip" if c.is_zip else "folder"
        print(f"  edge export  {c.source:3s} {c.host or '?':20s} {rel(c.path)} ({kind})", flush=True)
    for p in found.switch_logs:
        print(f"  switch log   {rel(p)}", flush=True)
    for p in found.alerts:
        print(f"  alerts csv   {rel(p)}", flush=True)
    for p in found.hm:
        print(f"  recordings   {rel(p)}", flush=True)
    for p in found.be_snapshots:
        print(f"  BE snapshot  {rel(p)}  (Kubernetes + host logs of the backend)", flush=True)
    if found.skipped:
        shown = ", ".join(rel(p) for p in found.skipped[:15])
        print(f"  not recognised ({len(found.skipped)}): {shown}{' ...' if len(found.skipped) > 15 else ''}", flush=True)


# ------------------------------------------------------------------ build
def build(db_path: Path, staging: Path, root: Path, configs, manifest, only, system: str | None, default_system: str,
          found: "Found | None" = None, full: bool = False):
    """Build the tables. By default only the newly parsed files are added (incremental.py): seconds instead of a
    full rebuild. `full` (or a database that can't be updated in place) rebuilds events / http_access /
    win_events from all of staging and every summary table;
    the per-folder side tables (source_files, config_files, prp2, switch_captures) add to what earlier loads
    put there: a file / config / recording / capture seen again replaces its own rows, everything else stays
    (so a folder with only switch captures doesn't wipe the edge files of an earlier load). alerts are
    replaced per system. Other systems' rows are never touched."""
    import duckdb
    con = open_db(db_path)
    con.execute("SET preserve_insertion_order=false")
    ensure_system_columns(con, default_system)
    def has(table):
        return any((staging / table).glob("*.parquet"))

    def staged(table):
        """FROM clause + system expression for a staging table (old staging files have no system column).
        The files are listed by name, as incremental.py does: DuckDB's own wildcard search finds nothing in a
        network folder (//server/share/...), where the databases live."""
        files = incremental.staged_files(staging, table)
        src = f"read_parquet([{', '.join(incremental._q(p.as_posix()) for p in files)}], union_by_name=true)"
        cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()}
        sysx = f"coalesce(system, '{default_system}')" if "system" in cols else f"'{default_system}'"
        excl = "system, ts, tz" if "system" in cols else "ts, tz"
        return src, sysx, excl

    utc = "CASE WHEN tz = 'UTC' THEN ts ELSE timezone('UTC', timezone(tz, ts)) END"
    inc = None if full else incremental.plan(con, staging)
    affected = []
    if inc is not None:
        print("adding only the newly parsed files (incremental; Rebuild everything does a full rebuild) ...", flush=True)
        progress("build", 2, "Adding the new files to the database")
        for tbl in incremental.TABLES:
            if tbl in inc:
                affected += incremental.append(con, tbl, inc[tbl], default_system, utc)
        if not inc:
            print("  nothing new: every parsed file is already in the database", flush=True)
    if inc is None and has("events"):
        print("building events ...", flush=True)
        progress("build", 2, "Reading all parsed files into the events table")
        src, sysx, excl = staged("events")
        con.execute(f"""
            CREATE OR REPLACE TABLE events AS
            WITH raw AS (
                SELECT {sysx} AS system, * EXCLUDE ({excl}), ts AS ts_logged, tz AS ts_logged_tz, {utc} AS ts_utc
                FROM {src}
            ),
            -- switch captures contain the same messages several times (repeated `show log` dumps)
            sw AS (
                SELECT * EXCLUDE (rn) FROM (
                    SELECT *, row_number() OVER (PARTITION BY system, host, ts_logged, logger, pid, tag, message, repeat_count
                                                 ORDER BY file, line_no) AS rn
                    FROM raw WHERE source = 'switch') WHERE rn = 1
            )
            SELECT * FROM raw WHERE source <> 'switch'
            UNION ALL BY NAME SELECT * FROM sw
            ORDER BY ts_utc
        """)
    if inc is None and has("http_access"):
        print("building http_access ...", flush=True)
        progress("build", 30, "Web access logs")
        src, sysx, excl = staged("http_access")
        con.execute(f"""CREATE OR REPLACE TABLE http_access AS
            SELECT {sysx} AS system, * EXCLUDE ({excl}), ts AS ts_utc FROM {src} ORDER BY ts_utc""")
    if inc is None and has("win_events"):
        print("building win_events ...", flush=True)
        progress("build", 32, "Windows event logs")
        src, sysx, excl = staged("win_events")
        con.execute(f"""CREATE OR REPLACE TABLE win_events AS
            SELECT {sysx} AS system, * EXCLUDE ({excl}), ts AS ts_logged, {utc} AS ts_utc
            FROM {src} ORDER BY ts_utc""")

    progress("build", 34, "Clock corrections")
    # hosts & clock corrections (per system: switch names repeat across systems)
    if inc is None:
        con.execute("""CREATE OR REPLACE TABLE host_clock (system VARCHAR, host VARCHAR, role VARCHAR,
                       skew_seconds DOUBLE DEFAULT 0, note VARCHAR, PRIMARY KEY (system, host))""")
        con.execute("INSERT OR REPLACE INTO host_clock (system, host, role, skew_seconds, note) "
                    "SELECT DISTINCT system, host, source, 0, NULL FROM events")
        old_skew = {}
    else:   # keep every correction; new hosts get a row; remember the old values to see what changes
        old_skew = {(r[0], r[1]): r[2] for r in con.execute("SELECT system, host, skew_seconds FROM host_clock").fetchall()}
        new_hosts = sorted({(a[0], a[1]) for a in affected} - set(old_skew))
        for sys_, host in new_hosts:
            con.execute("INSERT OR IGNORE INTO host_clock (system, host, role, skew_seconds, note) "
                        "SELECT system, host, any_value(source), 0, NULL FROM events WHERE system = ? AND host = ? "
                        "GROUP BY system, host", [sys_, host])
    # Switch clock skew estimate, per capture, from the most recent capture of each switch:
    #   * best: "Current time" from show system uptime (the switch's clock, read during the capture)
    #   * else: the last line of the LIVE log (show log messages), written just before the capture started.
    #     Dumps of rotated files (show log messages.0.gz ...) end days earlier and are not used.
    # Lines parsed before commands were recorded (no "command" in extra) count as live, as before.
    caps = []
    found = found or Found()
    for p in found.switch_logs if "switch" in only and system else []:
        key, _, start = switch_capture(p)
        if start:
            caps.append((system, key, start))
    con.execute("CREATE TABLE IF NOT EXISTS switch_captures (system VARCHAR, file VARCHAR, capture_local TIMESTAMP)")
    if caps:   # captures of earlier loads are kept: their lines are still in the database
        con.executemany("DELETE FROM switch_captures WHERE system = ? AND file = ?", [c[:2] for c in caps])
        con.executemany("INSERT INTO switch_captures (system, file, capture_local) VALUES (?, ?, ?)", caps)
    con.execute(f"""
        UPDATE host_clock h SET skew_seconds = -s.skew, note = s.note FROM (
            WITH per_cap AS (
                SELECT e.system, e.host, c.file, any_value(c.capture_local) AS cap_local,
                       max(e.ts_utc) FILTER (e.tag = 'SWITCH_CLOCK') AS clock_read,
                       max(e.ts_utc) FILTER (coalesce(e.tag NOT IN ('SWITCH_CLOCK', 'SWITCH_BOOTED'), TRUE)
                           AND coalesce(regexp_matches(json_extract_string(e.extra, '$.command'),
                                                       '^sh\\w* +log +messages *(\\||$)'), TRUE)) AS last_live
                FROM events e JOIN switch_captures c ON e.file = c.file AND e.system = c.system
                WHERE e.source = 'switch' GROUP BY e.system, e.host, c.file),
            best AS (
                SELECT system, host,
                       arg_max(epoch(coalesce(clock_read, last_live))
                               - epoch(timezone('UTC', timezone('{EDGE_TZ}', cap_local))), cap_local) AS skew,
                       arg_max(CASE WHEN clock_read IS NOT NULL THEN 'switch clock read with show system uptime'
                                    ELSE 'last line of the live log' END, cap_local) AS how
                FROM per_cap WHERE coalesce(clock_read, last_live) IS NOT NULL GROUP BY system, host)
            SELECT system, host, skew,
                   'ESTIMATE: switch clock ahead by ' || round(skew / 3600, 2) || ' h (' || how
                   || ' vs PuTTY capture start, operator PC in {EDGE_TZ}). Lower bound; refine if a known event exists.' AS note
            FROM best) s
        WHERE h.host = s.host AND h.system = s.system""")

    # NOTE: always name the columns in INSERTs. Databases from before systems existed got their `system`
    # column added at the END (ensure_system_columns), so the column order differs between databases.
    progress("build", 37, "File lists and config files")
    # manifest of every file we saw (including skipped ones)
    con.execute("""CREATE TABLE IF NOT EXISTS source_files (system VARCHAR, source VARCHAR, host VARCHAR, container VARCHAR,
                   file VARCHAR, size BIGINT, kind VARCHAR, component VARCHAR)""")
    con.execute("CREATE TABLE IF NOT EXISTS config_files (system VARCHAR, source VARCHAR, host VARCHAR, container VARCHAR, path VARCHAR, content VARCHAR)")
    if not manifest or not system:   # root not reachable: keep what we have
        print(f"WARNING: {root} not readable; keeping previous source_files/config_files/alerts/prp2 rows", flush=True)
        configs = None
    else:
        # the list grows with every load (a folder with only switch captures must not wipe the edge files of an
        # earlier load); a file seen again at the same place replaces its own row
        con.executemany("DELETE FROM source_files WHERE system = ? AND container = ? AND file = ?",
                        [(system, m["container"], m["file"]) for m in manifest])
        con.executemany("INSERT INTO source_files (system, source, host, container, file, size, kind, component) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        [(system, m["source"], m["host"], m["container"], m["file"], m["size"], m["kind"], m["component"]) for m in manifest])

    # config files as text (read everything first, so a vanished drive keeps the previous rows)
    rows = [] if configs is not None else None
    bad = []
    for c_sys, source, host, container, member in configs or []:
        try:
            data = container.read(member)
        except (OSError, KeyError, zipfile.BadZipFile) as e:    # one unreadable file: skip it, keep the others
            bad.append(f"{member} ({type(e).__name__})")
            continue
        rows.append((c_sys, source, host, str(container.path), member, redact(data[:2_000_000].decode("utf-8", "replace"))))
    if bad:
        print(f"WARNING: {len(bad)} config file(s) unreadable, skipped: {'; '.join(bad[:3])}{' ...' if len(bad) > 3 else ''}", flush=True)
    if configs and not rows:     # none readable (drive gone?): keep what the database has
        print("WARNING: no config file readable; keeping previous config_files rows", flush=True)
        rows = None
    if rows:   # replace the same config file of the same machine; other machines' / loads' configs stay
        con.executemany("DELETE FROM config_files WHERE system = ? AND host = ? AND path = ?",
                        sorted({(r[0], r[2], r[4]) for r in rows}))
        if rows:
            con.executemany("INSERT INTO config_files (system, source, host, container, path, content) VALUES (?,?,?,?,?,?)", rows)

    def exists(t):
        return con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [t]).fetchall()[0][0] > 0

    # pulse alerts export (Ana)
    if "ana" in only and system and found.alerts:
        csvs = "[" + ", ".join(f"'{c.as_posix()}'" for c in found.alerts) + "]"
        print("building alerts ...", flush=True)
        progress("build", 39, "Pulse alerts")
        con.execute(f"""CREATE OR REPLACE TEMP TABLE new_alerts AS
            SELECT * FROM read_csv({csvs}, header=true, all_varchar=true, null_padding=true, union_by_name=true)""")
        cols = [r[0] for r in con.execute("DESCRIBE new_alerts").fetchall()]
        ts_cols = [c for c in ("alert_time", "creation_time", "report_time", "consumed_at") if c in cols]
        num_cols = [c for c in ("distance_m", "score", "time_interval_s", "perpendicular_distance_m",
                                "birth_location_m", "velocity", "alert_delay") if c in cols]
        sel = ", ".join([f"TRY_CAST(replace(replace({c},'T',' '),'Z','') AS TIMESTAMP) AS {c}" for c in ts_cols] +
                        [f"TRY_CAST({c} AS DOUBLE) AS {c}" for c in num_cols])
        con.execute(f"CREATE OR REPLACE TEMP TABLE new_alerts AS SELECT ? AS system, * REPLACE ({sel}) FROM new_alerts", [system])
        if exists("alerts"):   # other systems' alerts stay; CSV columns may differ between exports
            con.execute("CREATE OR REPLACE TABLE alerts AS SELECT * FROM alerts WHERE system <> ? UNION ALL BY NAME SELECT * FROM new_alerts", [system])
        else:
            con.execute("CREATE TABLE alerts AS SELECT * FROM new_alerts")

    # prp2 recordings (heatmaps) metadata
    con.execute("""CREATE TABLE IF NOT EXISTS prp2_recordings (system VARCHAR, uuid VARCHAR, layer_type VARCHAR, sw_version VARCHAR,
                   start_time_utc TIMESTAMP, recording_timezone VARCHAR, cmd VARCHAR, n_files INT, total_bytes BIGINT,
                   first_file VARCHAR, last_file VARCHAR, info_json JSON)""")
    con.execute("CREATE TABLE IF NOT EXISTS prp2_files (system VARCHAR, uuid VARCHAR, file VARCHAR, ts_local TIMESTAMP, ts_utc TIMESTAMP, bytes BIGINT)")
    if "ana" in only and system and found.hm:
        print("building prp2 metadata ...", flush=True)
        progress("build", 40, "Heatmap recordings")
        files_rows, rec_rows = [], []
        for d in sorted(p for hm in found.hm for p in hm.iterdir() if p.is_dir()):
            info = next(d.glob("*-info.json"), None)
            j = json.loads(info.read_text(encoding="utf-8")) if info else {}
            parent = j.get("parent") or {}
            # names and sizes from one listing per folder (os.scandir): a recording has thousands of files, and a
            # stat per file over a share took hours (181,000 files on system 1051)
            prp = sorted((e.name, e.stat().st_size) for e in os.scandir(d) if e.name.endswith(".prp2") and e.is_file())
            for name, size in prp:
                m = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d)-(\d\d)-(\d\d)-(\d+)", name[:-5])
                ts = f"{m[1]} {m[2]}:{m[3]}:{m[4]}.{m[5]}" if m else None
                files_rows.append((system, d.name, name, ts, ts, size))
            rec_rows.append((system, d.name, j.get("layer_type"), j.get("sw_version"),
                             (parent.get("start_time") or "").replace("T", " ")[:26] or None,
                             parent.get("recording_timezone"), j.get("cmd"), len(prp),
                             sum(size for _, size in prp),
                             prp[0][0] if prp else None, prp[-1][0] if prp else None, json.dumps(j)))
        uuids = sorted({r[1] for r in rec_rows})   # recordings found again replace their rows; others stay
        for u in uuids:
            con.execute("DELETE FROM prp2_recordings WHERE system = ? AND uuid = ?", [system, u])
            con.execute("DELETE FROM prp2_files WHERE system = ? AND uuid = ?", [system, u])
        if rec_rows:
            con.executemany("INSERT INTO prp2_recordings (system, uuid, layer_type, sw_version, start_time_utc, recording_timezone, "
                             "cmd, n_files, total_bytes, first_file, last_file, info_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rec_rows)
        if files_rows:
            con.executemany("INSERT INTO prp2_files (system, uuid, file, ts_local, ts_utc, bytes) VALUES (?,?,?,?,?,?)", files_rows)
        con.execute(f"UPDATE prp2_files SET ts_utc = timezone('UTC', timezone('{EDGE_TZ}', ts_local)) WHERE system = ?", [system])

    if inc is None:
        apply_sql(con, default_system, pct=(42, 75))
        incremental.record_all(con, staging)      # from now on, loads of this system can be incremental
    else:
        # hosts whose clock correction changed (a newer switch capture): all their rows get the new time
        new_skew = {(r[0], r[1]): r[2] for r in con.execute("SELECT system, host, skew_seconds FROM host_clock").fetchall()}
        moved = sorted(k for k, v in new_skew.items() if k in old_skew and abs((v or 0) - (old_skew[k] or 0)) > 0.5)
        for sys_, host in moved:
            print(f"  clock correction of {host} changed: {old_skew[(sys_, host)] or 0:+.0f} s -> "
                  f"{new_skew[(sys_, host)] or 0:+.0f} s, re-timing its lines", flush=True)
        incremental.retime_hosts(con, moved)
        progress("build", 45, "Updating the summary tables for the new data")
        incremental.refresh_summaries(con, (DB_DIR / "derived.sql").read_text(encoding="utf-8"),
                                      [(a[0], a[1], a[2], a[3]) for a in affected], set(moved))
    progress("build", 96, "Saving the database")
    con.execute("CHECKPOINT")
    progress("build", 100, "Done")
    for (t,) in con.execute("SELECT table_name FROM information_schema.tables WHERE table_type='BASE TABLE' ORDER BY 1").fetchall():
        print(f"  {t:20s} {con.execute(f'SELECT count(*) FROM {t}').fetchone()[0]:>14,}")
    con.close()
    handover.release(db_path)


SYSTEM_TABLES = ["events", "http_access", "win_events", "host_clock", "switch_captures", "source_files",
                 "config_files", "alerts", "prp2_recordings", "prp2_files"]


def ensure_system_columns(con, default_system: str):
    """Databases built before systems existed: add the `system` column and give old rows the default."""
    for t in SYSTEM_TABLES:
        cols = [r[0] for r in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?", [t]).fetchall()]
        if cols and "system" not in cols:
            print(f"adding system column to {t} (existing rows -> {default_system}) ...", flush=True)
            con.execute(f"ALTER TABLE {t} ADD COLUMN system VARCHAR")
            con.execute(f"UPDATE {t} SET system = ?", [default_system])


DB_DIR = Path(__file__).resolve().parent.parent          # <repo>/db
PROJECT = DB_DIR.parent


def _project_config() -> dict:
    """[database] path and [ingest] default_root from the project's config.toml (if present)."""
    import tomllib
    f = Path(os.environ.get("PANDA_CONFIG", PROJECT / "config.toml"))
    try:
        with open(f, "rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


_CFG = _project_config()
# one database (and parse cache) per system: <folder>/<system>/logs.duckdb and <folder>/<system>/staging/
_sf = Path(_CFG.get("database", {}).get("folder", "db/data/systems"))
SYSTEMS_DIR = _sf if _sf.is_absolute() else PROJECT / _sf


def system_db(system: str) -> Path:
    return SYSTEMS_DIR / str(system) / "logs.duckdb"


def all_system_dbs() -> list[Path]:
    return sorted(SYSTEMS_DIR.glob("*/logs.duckdb")) if SYSTEMS_DIR.is_dir() else []
DEFAULT_ROOT = _CFG.get("ingest", {}).get("default_root") or ""
# rows loaded before systems existed (and folders where no system number can be found) get this one
DEFAULT_SYSTEM = str(_CFG.get("ingest", {}).get("default_system") or "1064")


def apply_sql(con, default_system: str = DEFAULT_SYSTEM, pct=(5, 55)):
    """(Re)create the views (views.sql) and the UI summary tables (derived.sql).
    `pct`: where the two steps start on the progress bar."""
    ensure_system_columns(con, default_system)
    labels = {"views.sql": "Clock-corrected time, severity and noise flags",
              "derived.sql": "Summary tables for the timeline, critical events and start screen"}
    for name, at in zip(("views.sql", "derived.sql"), pct):
        f = DB_DIR / name
        if f.exists():
            print(f"applying {name} ...", flush=True)
            progress("build", at, labels[name])
            con.execute(f.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--db", default=None, help="database file (default: <[database] folder>/<system>/logs.duckdb)")
    ap.add_argument("--sql-only", action="store_true", help="only re-apply views.sql + derived.sql "
                                                             "(to --system's database, or to every system's)")
    ap.add_argument("--staging", default=None, help="parquet staging dir (default: next to the database)")
    ap.add_argument("--workers", type=int, default=min(24, os.cpu_count() or 4))
    ap.add_argument("--only", default="ana,int,switch,be")
    ap.add_argument("--system", default=None, help="system number of the folder (default: read from the edge zips)")
    ap.add_argument("--fallback-system", default=None,
                    help="system to use when the folder has no edge export to read it from (e.g. switch logs only)")
    ap.add_argument("--switch-tz", default="UTC", help="timezone the switches log in (Junos default UTC)")
    ap.add_argument("--build-only", action="store_true", help="skip parsing; rebuild tables from staging")
    ap.add_argument("--parse-only", action="store_true", help="parse into staging but don't touch the DB "
                                                               "(can run while the web server is up)")
    ap.add_argument("--force", action="store_true", help="re-parse files that are already in staging")
    ap.add_argument("--full", action="store_true", help="rebuild the whole database from all parsed files "
                                                         "(default: add only the files that are new)")
    ap.add_argument("--from", dest="frm", default=None, help="only edge log files of this day or later (YYYY-MM-DD), "
                                                             "by the date in their name; default: all")
    ap.add_argument("--to", default=None, help="only edge log files of this day or earlier (YYYY-MM-DD)")
    ap.add_argument("--limit", type=int, default=0, help="debug: only run N tasks")
    ap.add_argument("--dry-run", action="store_true", help="only show what would be loaded")
    a = ap.parse_args()

    root = Path(a.root)
    import datetime as dt
    try:
        frm = dt.date.fromisoformat(a.frm) if a.frm else None
        to = dt.date.fromisoformat(a.to) if a.to else None
    except ValueError:
        ap.error("--from / --to must be dates: YYYY-MM-DD")
    if a.sql_only:
        dbs = [Path(a.db)] if a.db else [system_db(a.system)] if a.system else all_system_dbs()
        for i, db in enumerate(dbs):
            print(f"database {db}", flush=True)
            con = open_db(db)
            apply_sql(con, db.parent.name if not a.db else DEFAULT_SYSTEM,
                      pct=(100 * i / len(dbs) + 5 / len(dbs), 100 * i / len(dbs) + 55 / len(dbs)))
            con.execute("CHECKPOINT")
            con.close()
            handover.release(db)
        progress("build", 100, "Done")
        return
    if not a.root:
        ap.error("--root is required (or set [ingest] default_root in config.toml)")
    only = set(a.only.split(","))
    if not root.exists():
        sys.exit(f"ERROR: folder or file not found or not reachable: {root}")
    print(f"looking for logs in {root} (and its sub-folders) ...", flush=True)
    found = discover(root)
    report(found, root)
    system = detect_system(found, a.system)
    hosts = sorted({c.host for c in found.exports if c.host})
    be_repos = found.be_snapshots if "be" in only else []
    # the open system is a stand-in only for folders without edge logs: edge logs whose machine is unknown
    # (a raw folder with no prisma-210-1051 in its path) must never land in whatever system happens to be open
    edge_unknown = any(not c.host for c in found.exports)
    if not system and a.fallback_system and not edge_unknown and (found.switch_logs or found.alerts or be_repos):
        system = str(a.fallback_system)
        print(f"system {system}: no edge export in this folder to read the system number from, so it is loaded "
              f"into the system that is open", flush=True)
    elif system:
        print(f"system {system}" + ("" if a.system else f" (from {', '.join(hosts)})"), flush=True)
    if system:
        progress("found", 0, f"System {system}", system=system)
    db = Path(a.db).resolve() if a.db else system_db(system or "unknown")
    staging = Path(a.staging) if a.staging else db.parent / "staging"
    tasks, configs, manifest = plan(found, staging, only, a.switch_tz, system or "", frm, to)   # no system: refused below
    if frm or to:
        print(f"only edge log files dated {frm or '...'} to {to or '...'}", flush=True)
    if not manifest and not be_repos and not a.build_only:
        # nothing to load: stop here instead of rebuilding the whole database for nothing
        seen = f" Found {len(found.skipped)} file(s) / folder(s) it doesn't know, e.g. " + ", ".join(
            p.name for p in found.skipped[:5]) + "." if found.skipped else ""
        dates = " (none dated in the --from / --to range)" if (frm or to) and found.exports else ""
        sys.exit(f"ERROR: nothing familiar to load in {root}{dates}. Looked in all sub-folders for edge exports (zip "
                 f"or unzipped folders with prisma_logs/ and system_config/), raw edge log folders (pz log files and "
                 f"logs_from_<date>.zip archives), switch PuTTY captures and BE Elasticsearch snapshot folders "
                 f"(index.latest + indices/).{seen}")
    if (manifest or be_repos) and not system:
        # the Data tab asks the user for the number (pre-filled with what the logs themselves suggest) and runs
        # the load again with --system
        hint = suggest_system(found)
        print("@need_system " + json.dumps({"suggested": hint[0] if hint else None,
                                            "why": hint[1] if hint else None}), flush=True)
        sys.exit(f"ERROR: could not find the system number in {root}: its edge logs have no "
                 f"system_config/*_effective_params.yaml and no prisma-210-<n> / analyzer-210-<n> folder in their "
                 f"path. Give the system number" + (f" (the logs mention {hint[1]})" if hint else "")
                 + " (command line: --system <number>).")
    if not a.force:   # incremental: files parsed by an earlier run are reused
        before = len(tasks)
        def parsed(t):
            out = staging / TABLE_OF[t["kind"]] / f"{t['id']}.parquet"
            try:
                st = out.stat()
            except OSError:
                return False
            # a raw folder's live log keeps growing: parsed again when its source changed after it was parsed
            return t.get("mtime") is None or st.st_mtime >= t["mtime"]
        tasks = [t for t in tasks if not parsed(t)]
        print(f"{before - len(tasks)} files already in staging (use --force to re-parse)", flush=True)
    if a.limit:
        tasks = tasks[-a.limit:]
    print(f"{len(tasks)} files to parse ({sum(t['size'] for t in tasks)/1e9:.1f} GB), "
          f"{len(configs)} config files, {sum(1 for m in manifest if m['kind']=='skip')} skipped", flush=True)
    if a.dry_run:
        from collections import Counter
        for (src, comp), n in sorted(Counter((t["source"], t["component"]) for t in tasks).items()):
            print(f"  {src:6s} {comp:32s} {n:4d} files")
        for p in be_repos:
            print(f"  be     BE snapshot {p} (restored and exported on a real run)")
        return

    if not a.build_only:
        done = 0
        failed = []
        t0 = time.time()
        total_bytes = sum(t["size"] for t in tasks) or 1
        done_bytes = 0
        progress("parse", 0, "Reading log files", done=0, total=len(tasks), bytes_done=0, bytes_total=total_bytes)
        with ProcessPoolExecutor(max_workers=a.workers) as ex:
            futs = {ex.submit(run_task, t): t for t in tasks}
            for f in as_completed(futs):
                t = futs[f]
                done += 1
                done_bytes += t["size"]
                elapsed = time.time() - t0
                frac = done_bytes / total_bytes
                progress("parse", 100 * frac, "Reading log files", done=done, total=len(tasks),
                         bytes_done=done_bytes, bytes_total=total_bytes,
                         eta_s=round(elapsed / frac - elapsed) if frac > 0.02 else None)
                try:
                    r = f.result()
                    print(f"[{done}/{len(tasks)} {time.time()-t0:6.0f}s] {t['source']}:{t['file']} -> {r['rows']:,} rows ({r['secs']}s)", flush=True)
                except Exception:
                    failed.append(t["file"])
                    print(f"FAILED {t['file']}\n{traceback.format_exc()}", flush=True)
        if failed:
            print(f"{len(failed)} files failed: {failed}", flush=True)
        # BE snapshots last: their Elasticsearch needs memory the parse workers above were using
        be_failed = []
        for p in be_repos:
            print(f"BE snapshot {p}", flush=True)
            try:
                import be_snapshot
                be_snapshot.load(p, system, staging, force=a.force)
            except SystemExit as e:           # its own ERROR: message; the rest of the folder still loads
                be_failed.append(str(e.code).removeprefix("ERROR: "))
            except Exception as e:  # noqa: BLE001
                be_failed.append(f"{type(e).__name__}: {e}")
                print(traceback.format_exc(), flush=True)
        if be_failed:
            if not manifest:                  # the BE snapshot was all there was to load
                sys.exit(f"ERROR: BE snapshot not loaded: {'; '.join(be_failed)}")
            print(f"WARNING: BE snapshot not loaded (the other logs are): {'; '.join(be_failed)}", flush=True)
    if a.parse_only:
        print("parse-only: staging updated, database not touched", flush=True)
        return
    db.parent.mkdir(parents=True, exist_ok=True)
    print(f"database {db}", flush=True)
    build(db, staging, root, configs, manifest, only, system, system or DEFAULT_SYSTEM, found, full=a.full or a.force)


if __name__ == "__main__":
    try:
        main()
    except handover.Busy as e:
        sys.exit(f"ERROR: {e}")
