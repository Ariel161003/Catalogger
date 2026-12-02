"""Shared test set: real log files that the loader must be able to read.

The folder (config.toml [maintenance] test_set, a network share) holds real logs in any layout a real load
accepts: edge export zips or unzipped exports, switch PuTTY captures, whole site folders. Loose log files
are accepted too and tested as if they were inside an export's prisma_logs/ (event CSVs: event_viewer_logs/).

There is no expected output. A file passes when the loader
  1. recognises it (not skipped as unknown),
  2. parses it without an exception, and
  3. parses at least MIN_PARSED of its lines (a line the parser can't match gets no timestamp, or is dropped).
Each file is read up to MAX_LINES lines, in memory only: no database, no staging files.

    python maintenance/load_qa/test_set.py                    # check the configured folder
    python maintenance/load_qa/test_set.py --root <folder>    # check another folder
load_qa.py runs it as part of every QA run.
"""
from __future__ import annotations

import argparse
import io
import re
import sys
import time
import tomllib
import traceback
import zipfile
from concurrent.futures import ProcessPoolExecutor
from itertools import islice
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "db" / "ingest"))

MAX_LINES = 200_000
MIN_PARSED = 0.99
MAX_SAMPLES = 5
SKIP_OK = {"metrics", "dir"}        # skips that are by design, not a failure
NOT_LOGS = (".pid", ".lock")        # runtime files that real exports contain; the loader rightly ignores them
EVENT_KINDS = {"pz", "preprocessor", "rabbit", "telegraf", "mongod", "w32tm"}
_JUN_LINE = re.compile(r"^(?:---\(more[^)]*\)---\s*)*[A-Z][a-z]{2} +\d{1,2} \d\d:\d\d:\d\d +\S+ ")


def configured_root() -> str | None:
    try:
        cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    except OSError:
        return None
    return (cfg.get("maintenance") or {}).get("test_set") or None


# ------------------------------------------------------------------ one file
class _Counted:
    """Line iterator that keeps the lines read (up to the cap) for counting and samples."""

    def __init__(self, fh, cap):
        self.it = islice(fh, cap)
        self.lines = []

    def __iter__(self):
        for ln in self.it:
            self.lines.append(ln.rstrip("\r\n"))
            yield ln


def check_task(t: dict) -> dict:
    import parsers
    res = {"file": t["label"], "kind": t["kind"], "component": t.get("component"), "rows": 0, "lines": 0,
           "unparsed": 0, "samples": [], "truncated": False}
    t0 = time.time()
    zf = None
    try:
        import ingest
        zf, fh = ingest.open_text(t.get("zip"), t.get("member"), t.get("path"))   # same decoding as a real load
        with fh:
            src = _Counted(fh, MAX_LINES)
            ctx = {"source": t["source"], "host": t["host"], "component": t.get("component"), "file": t["label"],
                   "switch_tz": "UTC"} | (t.get("opts") or {})
            bad_lines = []
            n_rows = 0
            ok_rows = 0
            for rec in parsers.PARSERS[t["kind"]](src, ctx):
                n_rows += 1
                k = t["kind"]
                if k in EVENT_KINDS:
                    bad = rec.get("ts") is None or (rec.get("ts_inferred") and rec.get("extra") != "stdout-echo")
                elif k == "winevents":
                    bad = rec.get("ts") is None
                else:
                    bad = False
                if bad:
                    bad_lines.append(rec.get("line_no"))
                    if k == "winevents" and len(res["samples"]) < MAX_SAMPLES:   # CSV row no. != text line no.
                        res["samples"].append(f"TimeCreated not readable; message: {str(rec.get('message'))[:200]}")
                elif k == "juniper" and not str(rec.get("logger") or "").startswith("show "):
                    ok_rows += 1
            res["truncated"] = len(src.lines) >= MAX_LINES
            nonempty = [i for i, ln in enumerate(src.lines, 1) if ln.strip()]
            res["lines"] = len(nonempty)
            res["rows"] = n_rows
            if t["kind"] == "access":           # unmatched lines are dropped silently: compare with the input
                res["unparsed"] = max(0, len(nonempty) - n_rows)
                denom = len(nonempty)
            elif t["kind"] == "juniper":        # syslog-looking lines that produced no event
                looking = sum(1 for ln in src.lines if _JUN_LINE.match(ln))
                res["unparsed"] = max(0, looking - ok_rows)
                denom = looking
            else:
                res["unparsed"] = len(bad_lines)
                denom = n_rows
            res["parsed_pct"] = round(100.0 * (1 - res["unparsed"] / denom), 2) if denom else None
            if bad_lines and t["kind"] != "winevents":
                res["samples"] = [src.lines[i - 1][:300] for i in bad_lines[:MAX_SAMPLES] if i and i <= len(src.lines)]
            elif res["unparsed"] and t["kind"] == "access":
                res["samples"] = [ln[:300] for ln in src.lines if ln.strip() and not parsers._ACC.match(ln)][:MAX_SAMPLES]
        if res["lines"] == 0:
            res |= {"status": "empty"}
        elif n_rows == 0 or (res["parsed_pct"] is not None and res["parsed_pct"] < MIN_PARSED * 100):
            res |= {"status": "fail", "detail": f"only {res['parsed_pct'] or 0}% of lines parsed"}
        else:
            res |= {"status": "pass"}
    except Exception as e:
        res |= {"status": "error", "detail": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()[-2000:]}
    finally:
        if zf:
            zf.close()
    res["secs"] = round(time.time() - t0, 1)
    return res


# ------------------------------------------------------------------ the folder
def _loose_kind(p: Path):
    """A loose log file: classify it as if it were inside an edge export."""
    import ingest
    low = p.name.lower()
    member = f"event_viewer_logs/{p.name}" if low.endswith(".csv") else f"prisma_logs/{p.name}"
    return ingest.classify(member)


def plan_tasks(root: Path) -> tuple[list, list, list]:
    """-> (tasks, unrecognised, notes) using the loader's own discovery."""
    import ingest
    found = ingest.discover(root)
    tasks, unrecognised, notes = [], [], []
    rel = lambda p: str(Path(p).relative_to(root)) if str(p).startswith(str(root)) else str(p)
    for c in found.exports:
        host = c.host or ingest.EDGE_SOURCES[c.folder][1]
        for member, size in c.members():
            kind, comp, opts = ingest.classify(member)
            label = f"{rel(c.path)}!{member}" if c.is_zip else rel(c.path / member)
            if kind == "skip":
                if comp not in SKIP_OK and not member.lower().endswith(NOT_LOGS):
                    unrecognised.append({"file": label, "detail": f"not recognised by the loader ({comp})"})
                continue
            if kind == "config":
                continue
            tasks.append({"label": label, "zip": str(c.path) if c.is_zip else None,
                          "member": c.zip_name(member) if c.is_zip else None,
                          "path": None if c.is_zip else str(c.path / member), "kind": kind, "component": comp,
                          "opts": opts, "source": c.source, "host": host, "size": size})
    for p in found.switch_logs:
        tasks.append({"label": rel(p), "path": str(p), "kind": "juniper", "component": "junos", "opts": {},
                      "source": "switch", "host": p.stem, "size": p.stat().st_size})
    for p in found.alerts + found.hm:
        notes.append(f"{rel(p)}: alerts / recordings are loaded as side data; not checked here")
    for p in found.be_snapshots:
        notes.append(f"{rel(p)}: BE snapshot - needs an Elasticsearch restore, not checked here")
    for p in found.skipped:
        if p.is_file():
            kind, comp, opts = _loose_kind(p)
            if kind in ("skip", "config"):
                unrecognised.append({"file": rel(p), "detail": f"not recognised by the loader ({comp or kind})"})
            else:
                tasks.append({"label": rel(p) + "  (loose file)", "path": str(p), "kind": kind, "component": comp,
                              "opts": opts, "source": "test", "host": "test-set", "size": p.stat().st_size})
        elif p.is_dir():
            unrecognised.append({"file": rel(p), "detail": "folder not searched (too deep or unreadable)"})
    tasks.sort(key=lambda t: -t["size"])
    return tasks, unrecognised, notes


def run(root: str | None = None, workers: int = 8) -> dict:
    root = root or configured_root()
    if not root:
        return {"status": "not_configured", "ok": True, "detail": "no [maintenance] test_set in config.toml"}
    r = Path(root)
    t0 = time.time()
    try:
        exists = r.is_dir()
    except OSError:
        exists = False
    if not exists:
        return {"status": "unavailable", "ok": True, "root": root, "detail": "folder not reachable (share down?)"}
    tasks, unrecognised, notes = plan_tasks(r)
    if not tasks and not unrecognised:
        return {"status": "empty", "ok": True, "root": root, "files": [], "notes": notes,
                "detail": "the folder holds no log files yet"}
    if len(tasks) > 1 and workers > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(tasks))) as ex:
            files = list(ex.map(check_task, tasks))
    else:
        files = [check_task(t) for t in tasks]
    files += [{**u, "status": "unrecognised"} for u in unrecognised]
    bad = [f for f in files if f["status"] in ("fail", "error", "unrecognised")]
    return {"status": "fail" if bad else "pass", "ok": not bad, "root": root, "files": files, "notes": notes,
            "passed": sum(f["status"] == "pass" for f in files), "total": len(files),
            "secs": round(time.time() - t0, 1)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="folder to check (default: config.toml [maintenance] test_set)")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    rep = run(a.root, a.workers)
    print(f"test set: {rep['status']}  {rep.get('root', '')}  {rep.get('detail', '')}")
    for f in rep.get("files", []):
        pct = f"{f['parsed_pct']}%" if f.get("parsed_pct") is not None else ""
        print(f"  {f['status']:<12} {pct:>8} {f.get('lines', ''):>8}  {f['file']}  {f.get('detail', '')}")
        for s in f.get("samples", [])[:2]:
            print(f"      unparsed: {s[:140]}")
    for n in rep.get("notes", []):
        print(f"  note: {n}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
