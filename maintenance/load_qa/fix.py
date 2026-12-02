"""Fix mode: commit the load-qa-agent's tested patch on its own branch, with no human step.

Runs after diagnose.py (load_qa.py --diagnose --fix). It never touches your working copy or your branch:
  1. only a patch that diagnose.py tested as "verified" or "improved" (fixes something, breaks nothing) is used;
  2. a git worktree of the current commit is made in a temp folder, on a new branch load-qa/auto-fix-<date>;
  3. the patch is applied there and the whole QA (golden cases + shared test set) runs again there;
  4. only if nothing that passed before fails, and at least one failure is fixed, it is committed on that branch;
     otherwise the branch is deleted and nothing changes;
  5. the temp worktree is always removed. The branch is not pushed and not merged: merging it is your call.

If the loader or QA files have uncommitted changes, the fix is not applied (the patch was tested against your
working copy, the branch starts from the last commit, so they could differ); the patch file is still there.

    python maintenance/load_qa/fix.py            # apply the latest diagnosis' patch now (same rules)
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import diagnose

HERE = diagnose.HERE
ROOT = diagnose.ROOT
REPORTS = diagnose.REPORTS
FIX_STATE = REPORTS / "fix-state.json"
WATCH = ["db/ingest", "maintenance/load_qa", "config.toml"]   # must be committed for the fix to start from them
ELIGIBLE = ("verified", "improved")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(*args, cwd=ROOT, check=True) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=NO_WINDOW)
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout.strip()


def _python() -> str:
    py = Path(sys.executable)
    if py.name.lower() == "pythonw.exe" and (py.parent / "python.exe").exists():
        py = py.parent / "python.exe"
    return str(py)


def _branch_name() -> str:
    base = f"load-qa/auto-fix-{datetime.now():%Y-%m-%d}"
    name, i = base, 2
    while _git("branch", "--list", name):
        name, i = f"{base}-{i}", i + 1
    return name


def _save(state: dict) -> dict:
    FIX_STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    with open(REPORTS / "history.log", "a", encoding="utf-8") as fh:
        fh.write(f"{state['at']} FIX {state['status']} {state.get('branch') or ''} {state.get('detail', '')[:200]}\n")
    return state


def apply_fix() -> dict:
    """-> {"status": applied | already | not_eligible | skipped | failed, "detail", "branch"?, "commit"?}"""
    now = datetime.now().isoformat(timespec="seconds")
    try:
        dstate = json.loads(diagnose.DIAG_STATE.read_text(encoding="utf-8"))
        before_rep = json.loads(diagnose.REPORT_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "not_eligible", "detail": "no diagnosis to apply"}
    fp = dstate.get("fingerprint")
    if dstate.get("patch_status") not in ELIGIBLE or not diagnose.PATCH.exists():
        return {"status": "not_eligible",
                "detail": f"the proposed fix is not safe to apply on its own ({dstate.get('patch_status')})"}
    if fp != diagnose.fingerprint(before_rep):
        return {"status": "not_eligible", "detail": "the diagnosis is for an older run"}
    try:
        old = json.loads(FIX_STATE.read_text(encoding="utf-8"))
        if old.get("fingerprint") == fp and old.get("status") in ("applied", "failed", "skipped"):
            return {**old, "status": "already", "was": old["status"]}
    except (OSError, ValueError):
        pass

    state = {"fingerprint": fp, "at": now}
    try:
        _git("rev-parse", "--git-dir")
    except (RuntimeError, OSError) as e:
        return _save({**state, "status": "skipped", "detail": f"not a git repository ({e})"})
    dirty = _git("status", "--porcelain", "--", *WATCH)
    if dirty:
        files = ", ".join(line.split(maxsplit=1)[-1] for line in dirty.splitlines()[:5])
        return _save({**state, "status": "skipped",
                      "detail": f"uncommitted changes in the loader / QA ({files}); commit them, then run "
                                f"maintenance/load_qa/fix.py, or apply the patch by hand"})

    base = _git("rev-parse", "HEAD")
    branch = _branch_name()
    tmp = Path(tempfile.mkdtemp(prefix="load-qa-fix-"))
    wt = tmp / "wt"
    created = False
    try:
        _git("worktree", "add", "-b", branch, str(wt), base)
        created = True
        ap = subprocess.run(["git", "apply", "--recount", "--whitespace=nowarn", str(diagnose.PATCH)], cwd=wt,
                            capture_output=True, text=True, creationflags=NO_WINDOW)
        if ap.returncode:
            raise RuntimeError(f"the patch does not apply to the last commit: {ap.stderr.strip()[-300:]}")
        qa = subprocess.run([_python(), str(wt / "maintenance" / "load_qa" / "load_qa.py")], cwd=wt,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                            creationflags=NO_WINDOW)
        try:
            after_rep = json.loads((wt / "maintenance" / "load_qa" / "reports" / "load-qa-latest.json")
                                   .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise RuntimeError(f"the QA did not run on the fixed branch (exit {qa.returncode}): "
                               f"{(qa.stderr or qa.stdout)[-300:]}")
        before, seen = diagnose.failed(before_rep), diagnose.checked(before_rep)
        after = [f for f in diagnose.failed(after_rep) if f in seen]
        new = [f for f in after if f not in before]
        fixed = [f for f in before if f not in after]
        if new or not fixed:
            why = f"newly failing: {', '.join(new)}" if new else "it fixes none of the failures"
            raise RuntimeError(f"re-test on the branch: {why}")

        summary = dstate.get("summary", "").strip()
        try:                                       # the state keeps a short summary; the diagnosis has all of it
            m = re.search(r"\*\*Summary:\*\*\s*(.+)", diagnose.DIAG_MD.read_text(encoding="utf-8"))
            summary = m[1].strip() if m else summary
        except OSError:
            pass
        msg = (f"Load QA auto-fix: {len(fixed)} of {len(before)} failing checks fixed\n\n{summary}\n\n"
               f"Fixed: {', '.join(fixed)}\n"
               + (f"Still failing: {', '.join(after)}\n" if after else "")
               + f"Diagnosis: maintenance/load_qa/reports/load-qa-diagnosis.html (run {before_rep['run_at']})\n"
               f"Applied and re-tested by maintenance/load_qa/fix.py.\n\n"
               f"Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n")
        _git("add", "-A", "--", "db/ingest", "maintenance/load_qa/fixtures", cwd=wt)
        if not _git("diff", "--cached", "--name-only", cwd=wt):
            raise RuntimeError("the patch changed nothing")
        p = subprocess.run(["git", "commit", "-q", "-F", "-"], cwd=wt, input=msg, capture_output=True, text=True,
                           encoding="utf-8", creationflags=NO_WINDOW)
        if p.returncode:
            raise RuntimeError(f"git commit failed: {(p.stderr or p.stdout).strip()[-300:]}")
        commit = _git("rev-parse", "--short", "HEAD", cwd=wt)
        rest = f"; still failing: {len(after)}" if after else "; all checks pass"
        return _save({**state, "status": "applied", "branch": branch, "commit": commit, "base": base[:12],
                      "fixed": fixed, "remaining": after,
                      "detail": f"fixed {len(fixed)} of {len(before)}{rest}"})
    except Exception as e:
        if created:
            _git("worktree", "remove", "--force", str(wt), check=False)
            _git("branch", "-D", branch, check=False)
            created = False
        return _save({**state, "status": "failed", "detail": f"{type(e).__name__}: {e}"[:400]})
    finally:
        if created:
            _git("worktree", "remove", "--force", str(wt), check=False)
        _git("worktree", "prune", check=False)
        try:
            tmp.rmdir()
        except OSError:
            pass


def main():
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    r = apply_fix()
    print(json.dumps(r, indent=2))
    return 0 if r["status"] in ("applied", "already") else 1


if __name__ == "__main__":
    sys.exit(main())
