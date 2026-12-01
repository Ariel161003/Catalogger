"""load-qa: daily regression test for every log format the loader can read.

Runs each parser in db/ingest (edge/switch parsers, the edge file classifier, the BE line formats) on the
golden fixtures in fixtures/input and compares every output field with the reviewed results in
fixtures/expected. Writes a report (reports/load-qa-latest.html + .json, plus a dated copy) and, with
--notify, pops a Windows notification when something fails.

    python maintenance/load_qa/load_qa.py                 # run all cases, print a summary
    python maintenance/load_qa/load_qa.py --notify        # same + Windows notification on failure (the daily task)
    python maintenance/load_qa/load_qa.py --update ID ... # accept the current output of these cases as expected
    python maintenance/load_qa/load_qa.py --update-all    # accept all (only after reviewing the diff!)

Exit code: 0 = all passed, 1 = a case failed, 2 = the QA itself could not run.
Cases are listed in fixtures/cases.toml (how to add one is explained there).
"""
from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import subprocess
import sys
import tomllib
import traceback
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
INGEST = ROOT / "db" / "ingest"
FIX = HERE / "fixtures"
REPORTS = HERE / "reports"
STATE = REPORTS / "state.json"
KEEP_REPORTS = 30
WATCHED = [INGEST / "parsers.py", INGEST / "ingest.py", INGEST / "be_export.py"]
MAX_DIFFS = 8

sys.path.insert(0, str(INGEST))


# ------------------------------------------------------------------ running one case
def _norm(v):
    if isinstance(v, datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, tuple):
        return [_norm(x) for x in v]
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    return v


def _lines(path: Path):
    return path.read_text(encoding="utf-8").splitlines()


def run_case(case: dict) -> list:
    """-> list of output records (JSON-ready) for one case."""
    import parsers
    kind = case["parser"]
    path = FIX / "input" / case["input"]
    if kind == "edge_classify":
        import ingest
        out = []
        for m in _lines(path):
            k, comp, opts = ingest.classify(m)
            out.append({"input": m, "kind": k, "component": comp, "opts": opts,
                        "component_of": list(ingest.component_of(m))})
        return out
    if kind == "be_line":
        import be_export
        return [{"input": m, **dict(zip(("level", "logger", "thread", "message", "raw"), be_export.classify(m)))}
                for m in _lines(path)]
    if kind == "be_syslog":
        import be_export
        out = []
        for m in _lines(path):
            x = be_export._SYSLOG.match(m)
            rec = {"input": m, "matched": bool(x)}
            if x:
                rec |= {"ts": _norm(be_export._utc_naive(x[1])), "host": x[2], "process": x[3],
                        "pid": int(x[4]) if x[4] else None}
                rec |= dict(zip(("level", "logger", "thread", "message", "raw"), be_export.classify(x[5])))
            out.append(rec)
        return out
    if kind not in parsers.PARSERS:
        raise KeyError(f"unknown parser '{kind}' (not in parsers.PARSERS)")
    ctx = {"source": case.get("source", "int"), "host": case.get("host", "prisma-210-1064"),
           "component": case.get("component", "test"), "file": case["input"], "switch_tz": "UTC"}
    ctx |= case.get("opts", {})
    # same as ingest._open_lines: text with newline="" so the csv module sees quoted newlines
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        return [_norm(r) for r in parsers.PARSERS[kind](fh, ctx)]


def compare(expected: list, actual: list, input_lines: list[str]) -> list[dict]:
    """-> differences, one per (record, field), at most MAX_DIFFS."""
    diffs = []
    if len(expected) != len(actual):
        diffs.append({"record": None, "field": "record count", "expected": len(expected), "actual": len(actual)})
    for i, (e, a) in enumerate(zip(expected, actual)):
        for k in sorted(set(e) | set(a)):
            if e.get(k) != a.get(k):
                ln = e.get("line_no") or a.get("line_no")
                src = input_lines[ln - 1] if isinstance(ln, int) and 0 < ln <= len(input_lines) else e.get("input")
                diffs.append({"record": i, "field": k, "expected": e.get(k), "actual": a.get(k), "input_line": src})
                if len(diffs) >= MAX_DIFFS:
                    return diffs
    if len(actual) > len(expected):
        for a in actual[len(expected):][:3]:
            diffs.append({"record": "extra", "field": "*", "expected": None, "actual": a})
    elif len(expected) > len(actual):
        for e in expected[len(actual):][:3]:
            diffs.append({"record": "missing", "field": "*", "expected": e, "actual": None})
    return diffs[:MAX_DIFFS]


# ------------------------------------------------------------------ coverage
def coverage(cases: list[dict]) -> list[str]:
    """Formats the loader supports that have no fixture (a new parser added without a test)."""
    import be_export
    import parsers
    warn = []
    used = {c["parser"] for c in cases}
    for k in parsers.PARSERS:
        if k not in used:
            warn.append(f"parser '{k}' in parsers.PARSERS has no case in fixtures/cases.toml")
    # every BE line regex should be hit by at least one be_lines fixture
    be_inputs = [ln for c in cases if c["parser"] == "be_line" for ln in _lines(FIX / "input" / c["input"])]
    for name in [n for n in dir(be_export) if n.startswith("_") and n[1:].isupper()]:
        rx = getattr(be_export, name)
        if hasattr(rx, "match") and name not in ("_SYSLOG", "_CONT", "_LOGFMT_MSG", "_LV", "_TS"):
            if not any(rx.search(x) if name == "_LOGFMT_LV" else rx.match(x) for x in be_inputs):
                warn.append(f"BE pattern be_export.{name} is not exercised by any be_line fixture")
    return warn


# ------------------------------------------------------------------ main run
def _hashes():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:12] for p in WATCHED if p.exists()}


def run_all(only: set[str] | None = None) -> dict:
    cases = tomllib.loads((FIX / "cases.toml").read_text(encoding="utf-8"))["case"]
    results = []
    for c in cases:
        if only and c["id"] not in only:
            continue
        r = {"id": c["id"], "parser": c["parser"], "input": c["input"], "why": c.get("why", "")}
        exp_path = FIX / "expected" / f"{c['id']}.json"
        try:
            actual = run_case(c)
            r["records"] = len(actual)
            r["_actual"] = actual
            if not exp_path.exists():
                r |= {"status": "no_expected", "detail": f"missing {exp_path.relative_to(ROOT)}; run --update {c['id']}"}
            else:
                expected = json.loads(exp_path.read_text(encoding="utf-8"))
                diffs = compare(expected, actual, _lines(FIX / "input" / c["input"]))
                r |= {"status": "fail" if diffs else "pass", "diffs": diffs}
        except Exception as e:
            r |= {"status": "error", "detail": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()}
        results.append(r)
    prev = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    now = _hashes()
    changed = [f for f, h in now.items() if prev.get("hashes", {}).get(f) not in (None, h)]
    return {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "ok": all(r["status"] == "pass" for r in results),
        "passed": sum(r["status"] == "pass" for r in results),
        "total": len(results),
        "results": results,
        "coverage_warnings": coverage(cases) if not only else [],
        "code_changed_since_last_run": changed,
        "code_hashes": now,
    }


# ------------------------------------------------------------------ report
CSS = """
:root{--bg:#fff;--fg:#1d1d1f;--mut:#6b6b70;--line:#e3e3e6;--ok:#1a7f37;--bad:#c62828;--warn:#9a6700;--code:#f5f5f7}
@media (prefers-color-scheme:dark){:root{--bg:#161618;--fg:#ececef;--mut:#9a9aa2;--line:#2e2e33;--ok:#4cc26a;--bad:#ff6b6b;--warn:#e3b341;--code:#202024}}
body{background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,Segoe UI,sans-serif;margin:0;padding:24px 16px;max-width:1100px;margin:auto}
h1{font-size:20px;margin:0 0 4px} .mut{color:var(--mut)} .ok{color:var(--ok)} .bad{color:var(--bad)} .warn{color:var(--warn)}
table{border-collapse:collapse;width:100%;margin:12px 0} td,th{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
pre,code{background:var(--code);font:12px/1.4 Consolas,monospace;border-radius:4px} pre{padding:8px;overflow-x:auto;white-space:pre-wrap;word-break:break-all}
.case{border:1px solid var(--line);border-radius:8px;padding:12px 14px;margin:14px 0}
"""


def write_report(rep: dict) -> Path:
    REPORTS.mkdir(parents=True, exist_ok=True)
    clean = {**rep, "results": [{k: v for k, v in r.items() if k != "_actual"} for r in rep["results"]]}
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    js = json.dumps(clean, indent=2, ensure_ascii=False, default=str)
    (REPORTS / "load-qa-latest.json").write_text(js, encoding="utf-8")
    (REPORTS / f"load-qa-{stamp}.json").write_text(js, encoding="utf-8")

    e = html.escape
    verdict = ('<span class="ok">All formats load correctly</span>' if rep["ok"]
               else '<span class="bad">Modification needed: a log format no longer loads as expected</span>')
    rows = "".join(
        f'<tr><td><a href="#{e(r["id"])}">{e(r["id"])}</a></td><td>{e(r["parser"])}</td>'
        f'<td class="{"ok" if r["status"] == "pass" else "bad"}">{e(r["status"])}</td>'
        f'<td>{r.get("records", "")}</td><td class="mut">{e(r["why"])}</td></tr>' for r in rep["results"])
    detail = ""
    for r in rep["results"]:
        if r["status"] == "pass":
            continue
        body = f'<p>{e(r.get("detail", ""))}</p>'
        if r.get("traceback"):
            body += f'<pre>{e(r["traceback"])}</pre>'
        for d in r.get("diffs", []):
            body += (f'<p><b>record {e(str(d["record"]))}, field <code>{e(str(d["field"]))}</code></b></p>'
                     + (f'<p class="mut">input line:</p><pre>{e(str(d.get("input_line")))}</pre>' if d.get("input_line") else "")
                     + f'<p class="mut">expected:</p><pre>{e(json.dumps(d["expected"], ensure_ascii=False, default=str))}</pre>'
                     + f'<p class="mut">actual:</p><pre>{e(json.dumps(d["actual"], ensure_ascii=False, default=str))}</pre>')
        detail += (f'<div class="case" id="{e(r["id"])}"><h3 class="bad">{e(r["id"])} - {e(r["status"])}</h3>'
                   f'<p class="mut">parser <code>{e(r["parser"])}</code>, input <code>fixtures/input/{e(r["input"])}</code>. '
                   f'{e(r["why"])}</p>{body}</div>')
    extra = ""
    if rep["code_changed_since_last_run"]:
        extra += f'<p class="warn">Loader code changed since the last run: {e(", ".join(rep["code_changed_since_last_run"]))}</p>'
    for w in rep["coverage_warnings"]:
        extra += f'<p class="warn">Coverage: {e(w)}</p>'
    page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Load QA report</title><style>{CSS}</style></head><body>
<h1>Load QA: {verdict}</h1>
<p class="mut">{e(rep["run_at"])} &middot; {rep["passed"]}/{rep["total"]} cases passed &middot; maintenance/load_qa/load_qa.py</p>
{extra}
<table><tr><th>case</th><th>parser</th><th>status</th><th>records</th><th>protects</th></tr>{rows}</table>
{detail}
{"" if rep["ok"] else '<p class="mut">Next step: ask Claude to run the <b>load-qa-agent</b> - it reads this report, finds the cause and writes a fix proposal next to it (reports/load-qa-diagnosis.md).</p>'}
</body></html>"""
    latest = REPORTS / "load-qa-latest.html"
    latest.write_text(page, encoding="utf-8")
    (REPORTS / f"load-qa-{stamp}.html").write_text(page, encoding="utf-8")

    for ext in ("json", "html"):   # keep the last KEEP_REPORTS dated reports
        old = sorted(REPORTS.glob(f"load-qa-20*.{ext}"))[:-KEEP_REPORTS]
        for p in old:
            p.unlink(missing_ok=True)
    with open(REPORTS / "history.log", "a", encoding="utf-8") as fh:
        fh.write(f'{rep["run_at"]} {"PASS" if rep["ok"] else "FAIL"} {rep["passed"]}/{rep["total"]}'
                 f'{" failed=" + ",".join(r["id"] for r in rep["results"] if r["status"] != "pass") if not rep["ok"] else ""}\n')
    STATE.write_text(json.dumps({"hashes": rep["code_hashes"], "last_run": rep["run_at"], "ok": rep["ok"]}, indent=2),
                     encoding="utf-8")
    return latest


def notify(title: str, message: str, report: Path):
    ps = HERE / "notify.ps1"
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps),
                        "-Title", title, "-Message", message, "-Open", str(report)],
                       check=True, timeout=60, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        # fall back to a plain message box so a failure is never silent
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"{message}\n\nReport: {report}", title, 0x30 | 0x40000)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--notify", action="store_true", help="Windows notification when a case fails")
    ap.add_argument("--notify-always", action="store_true", help="notify on success too (to test the notification)")
    ap.add_argument("--update", nargs="+", metavar="ID", help="write the current output as expected for these cases")
    ap.add_argument("--update-all", action="store_true")
    a = ap.parse_args()
    # pythonw (the scheduled task) has no console; keep prints harmless
    if sys.stdout is None:
        sys.stdout = sys.stderr = io.StringIO()

    if a.update or a.update_all:
        rep = run_all(set(a.update) if a.update else None)
        for r in rep["results"]:
            if "_actual" not in r:
                print(f"{r['id']}: ERROR {r.get('detail')} - not updated")
                continue
            p = FIX / "expected" / f"{r['id']}.json"
            p.write_text(json.dumps(r["_actual"], indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"{r['id']}: {'unchanged' if r['status'] == 'pass' else 'UPDATED'} ({r['records']} records) -> {p.relative_to(ROOT)}")
        print("Review the updated expected files before keeping them.")
        return 0

    try:
        rep = run_all()
        report = write_report(rep)
    except Exception as e:
        if a.notify or a.notify_always:
            REPORTS.mkdir(parents=True, exist_ok=True)
            err = REPORTS / "load-qa-crash.txt"
            err.write_text(traceback.format_exc(), encoding="utf-8")
            notify("Load QA could not run", f"{type(e).__name__}: {e}", err)
        raise SystemExit(2)

    for r in rep["results"]:
        print(f"  {r['status']:<12} {r['id']:<16} {r.get('records', '')!s:>4}  {r.get('detail', '')}")
    for w in rep["coverage_warnings"]:
        print(f"  coverage: {w}")
    if rep["code_changed_since_last_run"]:
        print(f"  code changed since last run: {', '.join(rep['code_changed_since_last_run'])}")
    print(f"{'PASS' if rep['ok'] else 'FAIL'} {rep['passed']}/{rep['total']}  report: {report}")

    if (a.notify and not rep["ok"]) or a.notify_always:
        bad = [r["id"] for r in rep["results"] if r["status"] != "pass"]
        if rep["ok"]:
            notify("Load QA passed", f"All {rep['total']} log formats load correctly.", report)
        else:
            notify("Load QA: modification needed",
                   f"{len(bad)} of {rep['total']} log formats broke: {', '.join(bad)}. Click to open the report.", report)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
