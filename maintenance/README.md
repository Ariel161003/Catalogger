# Maintenance agents

Each tool that keeps Catalogger healthy has a folder here. If it has a Claude Code subagent, the agent's definition is in `.claude/agents/`, because that is the only place Claude Code looks for subagents.

| Agent | Folder | Runs | Does |
|---|---|---|---|
| **load-qa-agent** | `load_qa/` | daily 07:00 (Windows Task Scheduler) | Checks that every log format still loads correctly. Shows a Windows notification on failure. |

## load-qa

**What it tests.** Every log format the loader reads goes through its real parser:

- the edge and switch parsers: pz, supervisor, preprocessor, rabbit, telegraf, mongod, access logs, Windows events, Junos;
- the classifier that decides which parser each file in an edge zip gets;
- every BE line format.

The output is compared field by field with reviewed expected results. A loader code change that breaks a format fails the next run.

```powershell
python maintenance/load_qa/load_qa.py                 # run now, print a summary
python maintenance/load_qa/load_qa.py --notify-always # also test the notification
python maintenance/load_qa/load_qa.py --update <id>   # accept a case's new output (review it first!)
powershell -ExecutionPolicy Bypass -File maintenance\load_qa\install_task.ps1 [-Time 09:30] [-Remove]
```

**The daily run** is the scheduled task "Catalogger Load QA".

- **On failure**, a notification stays on screen until you dismiss it. **Open report** opens `load_qa/reports/load-qa-latest.html`, which shows each failing case with the input line and the expected and actual values.
- **When the QA itself can't run**, the notification says so and points to `reports/load-qa-crash.txt`.
- **Every run** adds a line to `reports/history.log`. The last 30 dated reports are kept.

**When it fails**, ask Claude Code: *"run the load-qa-agent"*. The agent:

- re-runs the QA;
- works out for each failure whether it is a regression, an intended change or a fixture problem;
- writes the proposed fix to `load_qa/reports/load-qa-diagnosis.md`.

For now it only reports and changes no code. Its definition also describes a future fix mode, which applies the fix, re-runs the QA and reports that the fix was made.

**Adding a format or a tricky line:**

1. Put sample lines in `load_qa/fixtures/input/` and add a `[[case]]` to `fixtures/cases.toml`.
2. Run `--update <id>`.
3. Check every value in `fixtures/expected/<id>.json` by hand.

The coverage check warns about a parser in `parsers.PARSERS`, or a BE pattern, that has no fixture.

**Known gaps** (the current behaviour, locked in by the fixtures):

- `backoffice_v2_nginx_error.log` and `w32tm.log` are sent to the pz parser, but they are not in pz format, so their lines load without a timestamp.
- The nginx access parser stores a referer of `-` as the text "-" instead of NULL.

Fixing either one means changing the expected output with `--update`.
