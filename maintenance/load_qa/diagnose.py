"""Automatic diagnosis of a failed load-qa run.

Starts Claude Code headless with the load-qa-agent (read-only: Read, Grep, Glob). The agent answers with a
diagnosis and a proposed fix as a git patch. This script saves both, then tests the patch on a throwaway
copy of the loader code: the real code is never changed.

    python maintenance/load_qa/diagnose.py              # diagnose reports/load-qa-latest.json
    python maintenance/load_qa/diagnose.py --force      # even if this failure was already diagnosed

Writes reports/load-qa-diagnosis.{md,html} and reports/load-qa-fix.patch.
load_qa.py --diagnose calls this automatically when a run fails.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REPORTS = HERE / "reports"
REPORT_JSON = REPORTS / "load-qa-latest.json"
DIAG_MD = REPORTS / "load-qa-diagnosis.md"
DIAG_HTML = REPORTS / "load-qa-diagnosis.html"
PATCH = REPORTS / "load-qa-fix.patch"
DIAG_STATE = REPORTS / "diagnosis-state.json"

MODEL = "opus"            # the diagnosis needs the strongest model
BUDGET_USD = 5.0          # hard spending cap per diagnosis
TIMEOUT_S = 25 * 60
PATCHABLE = ("db/ingest/", "maintenance/load_qa/fixtures/")

PROMPT = """The daily Load QA run failed. The report is maintenance/load_qa/reports/load-qa-latest.json.
Diagnose every failing golden case and every failing shared test-set file following your instructions,
and answer in the strict format
(<diagnosis>...</diagnosis> then <patch>...</patch>)."""


def failed(rep: dict) -> list[str]:
    """Everything that failed in a report: golden case ids + shared test-set files."""
    bad = sorted(r["id"] for r in rep["results"] if r["status"] != "pass")
    ts = rep.get("test_set") or {}
    bad += sorted(f"test-set:{f['file']}" for f in ts.get("files", []) if f["status"] in ("fail", "error", "unrecognised"))
    return bad


def checked(rep: dict) -> set[str]:
    """Every check a report ran, failed or not (same names as failed())."""
    ts = rep.get("test_set") or {}
    return {r["id"] for r in rep["results"]} | {f"test-set:{f['file']}" for f in ts.get("files", [])}


def fingerprint(rep: dict) -> str:
    """Same failing cases + same loader code = same failure; don't pay to diagnose it twice."""
    return hashlib.sha256(json.dumps([failed(rep), rep.get("code_hashes")], sort_keys=True).encode()).hexdigest()[:16]


def already_diagnosed() -> bool:
    """True if the failure in the latest report was diagnosed before (diagnose() will reuse it, free)."""
    try:
        rep = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
        state = json.loads(DIAG_STATE.read_text(encoding="utf-8"))
        return state.get("fingerprint") == fingerprint(rep) and DIAG_HTML.exists()
    except (OSError, ValueError):
        return False


def _claude() -> str:
    exe = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude.exe")
    if not Path(exe).exists():
        raise FileNotFoundError("Claude Code CLI not found (looked on PATH and in ~/.local/bin)")
    return exe


def run_agent(model: str, budget: float) -> dict:
    cmd = [_claude(), "-p", PROMPT,
           "--agent", "load-qa-agent", "--model", model,
           "--output-format", "json", "--max-budget-usd", str(budget),
           "--permission-prompts", "none", "--no-session-persistence",
           "--allowedTools", "Read", "Grep", "Glob",
           "--disallowedTools", "Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch"]
    sys.path.insert(0, str(HERE))
    import test_set
    share = test_set.configured_root()
    if share:                                      # let it read the real test-set files, not just samples
        cmd[1:1] = ["--add-dir", str(share)]
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=TIMEOUT_S, stdin=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError(f"claude exited {p.returncode}: {(p.stderr or p.stdout)[-800:]}")
    if out.get("is_error"):
        raise RuntimeError(f"claude reported an error: {str(out.get('result'))[-800:]}")
    return out


def parse_answer(text: str) -> tuple[str, str | None]:
    d = re.search(r"<diagnosis>\s*(.*?)\s*</diagnosis>", text, re.S)
    if not d:
        raise ValueError("the agent's answer has no <diagnosis> block")
    m = re.search(r"<patch>\s*(.*?)\s*</patch>", text, re.S)
    patch = (m[1] if m else "").strip()
    patch = re.sub(r"^```(?:diff|patch)?\s*\n|\n```\s*$", "", patch).strip()   # tolerate a fenced block
    return d[1].strip(), (patch + "\n" if patch and patch.upper() != "NONE" else None)


def verify_patch(patch: str, before_rep: dict) -> dict:
    """Apply the patch to a throwaway copy of the loader + QA, run the QA there and compare the failures
    with the real run's: what it fixes, what still fails, what it newly breaks. Only checks the real run
    also ran are compared: files added to the shared test set in between are not the patch's doing."""
    before = failed(before_rep)
    files = re.findall(r"^\+\+\+ b/(\S+)", patch, re.M) + re.findall(r"^--- a/(\S+)", patch, re.M)
    bad = sorted({f for f in files if not f.startswith(PATCHABLE)})
    if bad:
        return {"status": "rejected", "detail": f"the patch touches files it may not change: {', '.join(bad)}"}
    with tempfile.TemporaryDirectory(prefix="load-qa-verify-") as tmp:
        t = Path(tmp)
        shutil.copytree(ROOT / "db" / "ingest", t / "db" / "ingest", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(HERE, t / "maintenance" / "load_qa", ignore=shutil.ignore_patterns("reports", "__pycache__"))
        if (ROOT / "config.toml").exists():          # so the copy checks the shared test set too
            shutil.copy2(ROOT / "config.toml", t / "config.toml")
        (t / "fix.patch").write_text(patch, encoding="utf-8", newline="\n")
        ap = subprocess.run(["git", "apply", "--recount", "--whitespace=nowarn", "fix.patch"], cwd=t,
                            capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if ap.returncode:
            return {"status": "does_not_apply", "detail": ap.stderr.strip()[-600:]}
        py = Path(sys.executable)
        if py.name.lower() == "pythonw.exe" and (py.parent / "python.exe").exists():
            py = py.parent / "python.exe"
        qa = subprocess.run([str(py), str(t / "maintenance" / "load_qa" / "load_qa.py")], cwd=t,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        output = qa.stdout[-3000:] + qa.stderr[-1500:]
        try:
            after_rep = json.loads((t / "maintenance" / "load_qa" / "reports" / "load-qa-latest.json")
                                   .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "still_fails", "detail": f"the QA did not run on the patched copy (exit {qa.returncode})",
                    "output": output}
    seen = checked(before_rep)
    before_set, after_all = set(before), failed(after_rep)
    after = [f for f in after_all if f in seen]
    unseen = [f for f in after_all if f not in seen]       # appeared on the share after the real run
    fixed = [f for f in before if f not in after]
    new = [f for f in after if f not in before_set]
    extra = (f" (Not compared: {len(unseen)} failing file(s) added to the test set after the run.)"
             if unseen else "")
    if not after:
        return {"status": "verified", "detail": f"fixes all {len(before)} failing checks.{extra}",
                "output": output, "fixed": fixed, "remaining": [], "new": []}
    if new:
        status, detail = "breaks", f"newly failing: {', '.join(new)}."
    elif fixed:
        status, detail = "improved", f"fixes {len(fixed)} of {len(before)}; still failing: {', '.join(after)}."
    else:
        status, detail = "still_fails", f"fixes none of: {', '.join(after)}."
    return {"status": status, "detail": detail + extra, "output": output, "fixed": fixed, "remaining": after,
            "new": new}


PATCH_TEXT = {
    "verified": "Proposed fix tested on a copy of the code: all checks pass.",
    "improved": "Proposed fix tested on a copy of the code: it fixes some failures and breaks nothing;",
    "breaks": "Proposed fix tested on a copy of the code: it BREAKS checks that passed before;",
    "still_fails": "Proposed fix tested on a copy of the code: it fixes none of the failures;",
    "does_not_apply": "Proposed fix could not be applied to the current code.",
    "rejected": "Proposed fix rejected: it changes files outside db/ingest/ and the QA fixtures.",
    "none": "No code change proposed.",
}


def write_outputs(diag: str, patch: str | None, check: dict, meta: dict) -> None:
    head = (f"_Run {meta['run_at']} · diagnosed {meta['diagnosed_at']} · model {meta['model']} · "
            f"cost ${meta['cost_usd']:.2f} · {meta['turns']} turns_\n\n"
            f"**Patch check:** {PATCH_TEXT[check['status']]} {check.get('detail', '')}\n\n")
    if patch:
        PATCH.write_text(patch, encoding="utf-8", newline="\n")
    else:
        PATCH.unlink(missing_ok=True)
    md = head + diag + (f"\n\n## Proposed patch\n\n```diff\n{patch}```\n" if patch else "")
    if check.get("output") and check["status"] != "verified":
        md += f"\n\n## QA output on the patched copy\n\n```\n{check['output'].strip()}\n```\n"
    DIAG_MD.write_text(md, encoding="utf-8")

    e = html.escape
    ok = check["status"] in ("verified", "improved", "none")
    page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Load QA diagnosis</title><style>
:root{{--bg:#fff;--fg:#1d1d1f;--mut:#6b6b70;--line:#e3e3e6;--ok:#1a7f37;--bad:#c62828;--code:#f5f5f7}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161618;--fg:#ececef;--mut:#9a9aa2;--line:#2e2e33;--ok:#4cc26a;--bad:#ff6b6b;--code:#202024}}}}
body{{background:var(--bg);color:var(--fg);font:14px/1.55 system-ui,Segoe UI,sans-serif;max-width:1000px;margin:auto;padding:24px 16px}}
.mut{{color:var(--mut)}} .ok{{color:var(--ok)}} .bad{{color:var(--bad)}}
pre{{background:var(--code);font:12.5px/1.45 Consolas,monospace;border-radius:6px;padding:12px;white-space:pre-wrap;word-break:break-word}}
</style></head><body>
<h1>Load QA diagnosis</h1>
<p class="{'ok' if ok else 'bad'}"><b>{e(PATCH_TEXT[check['status']])}</b> {e(check.get('detail', ''))}</p>
<p class="mut">Run {e(meta['run_at'])} · diagnosed {e(meta['diagnosed_at'])} · {e(meta['model'])} · ${meta['cost_usd']:.2f}
 · <a href="load-qa-latest.html">test report</a>{' · <a href="load-qa-fix.patch">fix.patch</a>' if patch else ''}</p>
<pre>{e(diag)}</pre>
{f'<h2>Proposed patch</h2><pre>{e(patch)}</pre>' if patch else ''}
{f'<h2>QA output on the patched copy</h2><pre>{e(check["output"].strip())}</pre>' if check.get("output") and check["status"] != "verified" else ''}
</body></html>"""
    DIAG_HTML.write_text(page, encoding="utf-8")


def diagnose(force: bool = False, model: str = MODEL, budget: float = BUDGET_USD) -> dict:
    """-> {"status": "diagnosed" | "cached", "summary", "patch_status", "cost_usd", "path"}"""
    rep = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    if rep["ok"]:
        return {"status": "nothing_to_do", "summary": "the latest run passed", "path": REPORT_JSON}
    fp = fingerprint(rep)
    state = json.loads(DIAG_STATE.read_text(encoding="utf-8")) if DIAG_STATE.exists() else {}
    if not force and state.get("fingerprint") == fp and DIAG_HTML.exists():
        return {**state, "status": "cached", "path": DIAG_HTML}

    out = run_agent(model, budget)
    diag, patch = parse_answer(out.get("result") or "")
    check = verify_patch(patch, rep) if patch else {"status": "none"}
    meta = {"run_at": rep["run_at"], "diagnosed_at": datetime.now().isoformat(timespec="seconds"), "model": model,
            "cost_usd": float(out.get("total_cost_usd") or 0), "turns": out.get("num_turns", "?")}
    write_outputs(diag, patch, check, meta)
    m = re.search(r"\*\*Summary:\*\*\s*(.+)", diag)
    state = {"fingerprint": fp, "summary": (m[1].strip() if m else diag.splitlines()[0])[:220],
             "patch_status": check["status"], "cost_usd": meta["cost_usd"], "diagnosed_at": meta["diagnosed_at"]}
    DIAG_STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    with open(REPORTS / "history.log", "a", encoding="utf-8") as fh:
        fh.write(f"{meta['diagnosed_at']} DIAGNOSED patch={check['status']} cost=${meta['cost_usd']:.2f}\n")
    return {**state, "status": "diagnosed", "path": DIAG_HTML}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="diagnose even if this failure was already diagnosed")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--budget", type=float, default=BUDGET_USD, help="max USD for this diagnosis")
    a = ap.parse_args()
    r = diagnose(a.force, a.model, a.budget)
    print(f"{r['status']}: {r.get('summary', '')}")
    if r.get("patch_status"):
        print(f"patch: {PATCH_TEXT[r['patch_status']]}  cost: ${r.get('cost_usd', 0):.2f}")
    print(f"-> {r['path']}")


if __name__ == "__main__":
    sys.exit(main())
