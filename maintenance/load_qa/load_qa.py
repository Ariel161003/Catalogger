"""load-qa: daily regression test for every log format the loader can read.

Runs each parser in db/ingest (edge/switch parsers, the edge file classifier, the BE line formats) on the
golden fixtures in fixtures/input and compares every output field with the reviewed results in
fixtures/expected. Writes a report (reports/load-qa-latest.html + .json, plus a dated copy) and, with
--notify, pops a Windows notification when something fails.

    python maintenance/load_qa/load_qa.py                 # run all cases, print a summary
    python maintenance/load_qa/load_qa.py --notify        # same + Windows notification on failure
    python maintenance/load_qa/load_qa.py --notify --diagnose  # the daily task: on failure Claude diagnoses it too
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
    if kind == "zip_layout":
        # blocks separated by a blank line, each the member list of one zip -> where the export starts in it
        import ingest
        blocks = [b.splitlines() for b in path.read_text(encoding="utf-8").strip().split("\n\n")]
        return [{"names": b, "prefix": ingest.zip_prefix(b)} for b in blocks]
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
    # opened exactly as a real load opens it (ingest.open_text: encoding detection, newline="" for csv)
    import ingest
    _, fh = ingest.open_text(None, None, str(path))
    with fh:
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


def failures(rep: dict) -> list[str]:
    """Names of everything that failed: golden case ids + shared test-set files."""
    bad = [r["id"] for r in rep["results"] if r["status"] != "pass"]
    ts = rep.get("test_set") or {}
    bad += [f"test-set:{f['file']}" for f in ts.get("files", []) if f["status"] in ("fail", "error", "unrecognised")]
    return bad


def run_all(only: set[str] | None = None, with_test_set: bool = True) -> dict:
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
    ts = None
    if with_test_set and not only:
        import test_set
        try:
            ts = test_set.run()
        except Exception as e:
            ts = {"status": "error", "ok": False, "detail": f"{type(e).__name__}: {e}", "files": [],
                  "traceback": traceback.format_exc()[-2000:]}
    return {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "ok": all(r["status"] == "pass" for r in results) and (ts is None or ts["ok"]),
        "test_set": ts,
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
    ts = rep.get("test_set")
    ts_html = ""
    if ts:
        cls = {"pass": "ok", "fail": "bad", "error": "bad", "unavailable": "warn"}.get(ts["status"], "mut")
        ts_html = (f'<h2>Shared test set</h2><p class="mut">{e(ts.get("root", ""))}</p>'
                   f'<p class="{cls}"><b>{e(ts["status"])}</b>'
                   + (f' &middot; {ts["passed"]}/{ts["total"]} files read correctly &middot; {ts.get("secs", "")} s'
                      if "total" in ts else "") + f' {e(ts.get("detail", ""))}</p>')
        if ts.get("traceback"):
            ts_html += f'<pre>{e(ts["traceback"])}</pre>'
        if ts.get("files"):
            order = {"error": 0, "fail": 1, "unrecognised": 2, "empty": 3, "pass": 4}
            trs = ""
            for f in sorted(ts["files"], key=lambda f: order.get(f["status"], 5)):
                pct = f"{f['parsed_pct']}%" if f.get("parsed_pct") is not None else ""
                more = "".join(f"<pre>{e(s)}</pre>" for s in f.get("samples", []))
                if f.get("traceback"):
                    more += f"<pre>{e(f['traceback'])}</pre>"
                trs += (f'<tr><td class="{"ok" if f["status"] == "pass" else "bad"}">{e(f["status"])}</td>'
                        f'<td>{pct}</td><td>{f.get("lines", "")}{" (first)" if f.get("truncated") else ""}</td>'
                        f'<td>{e(f.get("kind", ""))}</td><td><code>{e(f["file"])}</code>'
                        f'<div class="mut">{e(f.get("detail", ""))}</div>{more}</td></tr>')
            ts_html += ('<table><tr><th>status</th><th>parsed</th><th>lines</th><th>parser</th><th>file</th></tr>'
                        f'{trs}</table>')
        for n in ts.get("notes", []):
            ts_html += f'<p class="mut">{e(n)}</p>'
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
<h2>Golden cases</h2>
<table><tr><th>case</th><th>parser</th><th>status</th><th>records</th><th>protects</th></tr>{rows}</table>
{detail}
{ts_html}
{"" if rep["ok"] else '<p class="mut">Diagnosis: <a href="load-qa-diagnosis.html">load-qa-diagnosis.html</a> (written automatically by the daily run, or run <code>python maintenance/load_qa/diagnose.py</code>).</p>'}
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
                 f'{_ts_short(rep)}'
                 f'{" failed=" + ",".join(failures(rep)) if not rep["ok"] else ""}\n')
    STATE.write_text(json.dumps({"hashes": rep["code_hashes"], "last_run": rep["run_at"], "ok": rep["ok"]}, indent=2),
                     encoding="utf-8")
    return latest


def _short_list(items: list[str], n: int = 4) -> str:
    """For a notification: the first few names, then '+N more'."""
    names = [i.replace("test-set:", "test set: ").split("!")[-1].split("  (")[0] for i in items]
    return ", ".join(names[:n]) + (f" +{len(names) - n} more" if len(names) > n else "")


def _ts_short(rep: dict) -> str:
    ts = rep.get("test_set")
    if not ts:
        return ""
    return f" test-set={ts['status']}" + (f" {ts['passed']}/{ts['total']}" if "total" in ts else "")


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
    ap.add_argument("--diagnose", action="store_true",
                    help="on failure, have Claude (load-qa-agent) diagnose it and propose a tested fix (diagnose.py)")
    ap.add_argument("--fix", action="store_true",
                    help="with --diagnose: commit a tested fix on its own branch load-qa/auto-fix-<date> (fix.py)")
    ap.add_argument("--update", nargs="+", metavar="ID", help="write the current output as expected for these cases")
    ap.add_argument("--update-all", action="store_true")
    a = ap.parse_args()
    # pythonw (the scheduled task) has no console; keep prints harmless
    if sys.stdout is None:
        sys.stdout = sys.stderr = io.StringIO()

    if a.update or a.update_all:
        rep = run_all(set(a.update) if a.update else None, with_test_set=False)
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
    ts = rep.get("test_set")
    if ts:
        print(f"  test set: {ts['status']}" + (f" {ts['passed']}/{ts['total']} files" if "total" in ts else "")
              + f"  {ts.get('detail', '')}")
        for f in ts.get("files", []):
            if f["status"] in ("fail", "error", "unrecognised"):
                print(f"    {f['status']:<12} {f['file']}  {f.get('detail', '')}")
    print(f"{'PASS' if rep['ok'] else 'FAIL'} {rep['passed']}/{rep['total']}{_ts_short(rep)}  report: {report}")

    bad = failures(rep)
    if (a.notify and not rep["ok"]) or a.notify_always:
        if rep["ok"]:
            notify("Load QA passed", f"All {rep['total']} log formats load correctly.", report)
        elif not a.diagnose:
            notify("Load QA: modification needed",
                   f"{len(bad)} checks failed: {_short_list(bad)}. Click to open the report.", report)
    if a.diagnose and not rep["ok"]:
        run_diagnosis(bad, rep["total"], report, a.notify or a.notify_always, fix=a.fix)
    return 0 if rep["ok"] else 1


def run_diagnosis(bad: list[str], total: int, report: Path, show: bool, fix: bool = False):
    import diagnose
    try:
        if show and not diagnose.already_diagnosed():
            notify("Load QA: modification needed",
                   f"{len(bad)} checks failed: {_short_list(bad)}. Claude is diagnosing it "
                   f"(a few minutes); a second notification follows.", report)
        r = diagnose.diagnose()
    except Exception as e:
        print(f"  diagnosis failed: {type(e).__name__}: {e}")
        if show:
            notify("Load QA: diagnosis failed", f"{len(bad)} checks failed ({_short_list(bad)}), but the automatic "
                   f"diagnosis failed: {type(e).__name__}: {str(e)[:150]}. Open the report.", report)
        return
    patch = diagnose.PATCH_TEXT[r["patch_status"]]
    print(f"  diagnosis {r['status']}: {r['summary']}\n  {patch}\n  -> {r['path']}")
    if fix:
        import fix as fixer
        try:
            f = fixer.apply_fix()
        except Exception as e:
            f = {"status": "failed", "detail": f"{type(e).__name__}: {e}"}
        print(f"  fix {f['status']}: {f.get('branch', '')} {f.get('detail', '')}")
        if f["status"] == "applied" or f["status"] == "already" and f.get("was") == "applied":
            again = " (earlier)" if f["status"] == "already" else ""
            if show:
                notify(f"Load QA: fixed automatically{again}",
                       f"{r['summary']} Fix {f['detail']}. Committed on branch {f['branch']} ({f['commit']}), "
                       f"not merged: git merge {f['branch']}", r["path"])
            return
        if f["status"] in ("failed", "skipped"):
            patch += f" Not applied automatically: {f['detail'][:160]}"
    if show:
        again = " (already diagnosed earlier)" if r["status"] == "cached" else ""
        notify(f"Load QA: diagnosis ready{again}", f"{r['summary']} {patch}", r["path"])


if __name__ == "__main__":
    sys.exit(main())
