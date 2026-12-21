# Maintenance agents

Each tool that keeps Catalogger healthy has a folder here. If it has a Claude Code subagent, the agent's definition is in `.claude/agents/`, because that is the only place Claude Code looks for subagents.

| Agent | Folder | Runs | Does |
|---|---|---|---|
| **load-qa-agent** | `load_qa/` | weekly, Sunday 07:00 (Windows Task Scheduler) | Checks that every log format still loads correctly. On failure, Claude diagnoses it, a tested fix is committed on its own branch, and a Windows notification tells you. |

## load-qa

**What it tests.** Two test sets, both run every time:

1. **Golden cases** (`load_qa/fixtures/`, in this repo). Hand-written sample lines for every format the loader reads, each with a reviewed correct parse result:
   - the edge and switch parsers: pz, supervisor, preprocessor, rabbit, telegraf, mongod, access logs, Windows events, Junos;
   - the classifier that decides which parser each file in an edge zip gets;
   - every BE line format.

   The output is compared field by field with the expected results, so a loader code change that breaks a format fails the next run.
2. **Shared test set** (network share `\\10.50.0.115\d\FCC\14.catalogger\Test-set`, set in `config.toml` `[maintenance] test_set`). Real log files, with no expected results. Anyone can drop files there.
   - **What you can drop:** anything a real load accepts (edge export zips or unzipped exports, switch PuTTY captures, whole site folders) plus loose log files. Loose files are tested as if they were in an export's `prisma_logs/`.
   - **When a file passes:** the loader recognises it, parses it without crashing, and parses at least 99% of its lines. A line it can't parse gets no timestamp, which is how a new or changed format shows up.
   - **Big files:** at most the first 200,000 lines of each file are read, in memory only (no database).
   - **What it doesn't check:** BE snapshots, alert CSVs and HM recordings are listed in the report but not checked.
   - **If the share is down,** the report shows a warning, which doesn't count as a failure.
   - `python maintenance/load_qa/test_set.py [--root <folder>]` checks a folder on its own.

```powershell
python maintenance/load_qa/load_qa.py                 # run now, print a summary
python maintenance/load_qa/load_qa.py --diagnose      # run; on failure also get Claude's diagnosis
python maintenance/load_qa/diagnose.py [--force]      # diagnose the latest failed report again
python maintenance/load_qa/fix.py                     # commit the latest tested patch on a branch now
python maintenance/load_qa/load_qa.py --notify-always # also test the notification
python maintenance/load_qa/load_qa.py --update <id>   # accept a case's new output (review it first!)
powershell -ExecutionPolicy Bypass -File maintenance\load_qa\install_task.ps1 [-Day Monday] [-Time 09:30] [-Remove]
```

**The weekly run** is the scheduled task "Catalogger Load QA" (`load_qa.py --notify --diagnose --fix`), Sundays 07:00, or as soon as the PC is on after that:

```
load_qa.py          16 golden cases + every file in the shared test set, no AI
  all pass  → stop, nothing shown
  any fail  → notification 1: "modification needed, Claude is diagnosing"
            → diagnose.py
                 load-qa-agent (Claude Opus, read-only: Read/Grep/Glob, max $5, 25 min timeout)
                   reads the report + loader code → diagnosis + proposed fix as a git patch
                 the patch is applied to a throwaway copy of the code and the QA runs there
            → fix.py (fix mode), only if the patch fixes something and breaks nothing:
                 new branch load-qa/auto-fix-<date> from your last commit, in a temp worktree
                 patch applied there, the whole QA runs again there
                 nothing newly failing + at least one fix → commit on that branch; else delete the branch
            → notification 2: "fixed automatically ... committed on branch X, not merged: git merge X"
                         or "diagnosis ready: <summary> ..." when no fix was committed (and why)
```

- **What you get:** `reports/load-qa-diagnosis.html` (also `.md`) and `reports/load-qa-fix.patch`.
  - The diagnosis says what broke, the evidence, the cause (file:line), and whether it is a regression, an intended change or a fixture problem.
  - The patch check says what the fix fixes and whether it breaks anything, tested on a copy of the code.
- **Fix mode never touches your working copy or your current branch.** It commits on a new local branch, which is not pushed and not merged. To take a fix: `git merge load-qa/auto-fix-<date>`. To drop it: `git branch -D load-qa/auto-fix-<date>`.
  - **No fix is committed when** the patch breaks a check that passed, fixes nothing, is only a classification (e.g. an intended change that needs `--update <id>`), or there is no patch.
  - **No fix is committed when** `db/ingest/`, `maintenance/load_qa/` or `config.toml` have uncommitted changes: the patch was tested on your working copy, but the branch starts from your last commit. Commit, then run `fix.py`, or apply the patch by hand (`git apply maintenance/load_qa/reports/load-qa-fix.patch`).
  - A failure gets at most one fix branch (`reports/fix-state.json`).
- **The same failure is diagnosed only once.** Same failing cases + same loader code reuse the saved diagnosis without calling Claude. `diagnose.py --force` re-diagnoses.
- **When the diagnosis can't run** (Claude CLI missing, not logged in, budget hit), notification 2 says so and you still have the test report.
- **When the QA itself can't run**, the notification says so and points to `reports/load-qa-crash.txt`.
- **Every run** adds a line to `reports/history.log` (and one per diagnosis, with its cost, and one per fix attempt). The last 30 dated reports are kept.

**Adding a format or a tricky line:**

1. Put sample lines in `load_qa/fixtures/input/` and add a `[[case]]` to `fixtures/cases.toml`.
2. Run `--update <id>`.
3. Check every value in `fixtures/expected/<id>.json` by hand.

The coverage check warns about a parser in `parsers.PARSERS`, or a BE pattern, that has no fixture.

**Known gaps** (the current behaviour, locked in by the fixtures):

- The nginx access parser stores a referer of `-` as the text "-" instead of NULL. Fixing it means changing the expected output with `--update access`.
- The diagnosing agent can't open files on the network share (Claude Code blocks `\\server\...` paths in a non-interactive run), so it works from the samples in the report.

Fixed 2026-12-13 (issue #2): raw edge log folders load, including the `logs_from_<date>.zip` rotation archives (the Hippo files in the shared test set), and old pz file names get the right component (golden case `edge_classify`).

Fixed 2026-12-02: the nginx error log and the UTF-16 w32tm log now parse (golden cases `nginx_error`, `w32tm`), and an export zipped with its folder around it (`Ana-extracted_logs_X/prisma_logs/...`) loads (`zip_layout`).
