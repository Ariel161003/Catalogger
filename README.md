# Catalogger

A log database plus a web UI for the Panda system. It covers all three layers in one place, on one clock:

| Layer | Source | Where it comes from |
|---|---|---|
| network | Juniper switches (AMI, RAM, pele) | `SW-logs\*.log` PuTTY captures |
| edge | Analyzer (`Ana`) and Interrogator (`Int`) machines | `Ana\extracted_logs_*.zip`, `Int\extracted_logs_*.zip` |
| backend | BE Kubernetes cluster | the BE's Elasticsearch snapshot folder (e.g. `BE LOGS\`), loaded like the rest |

### Systems

The database can hold several **systems**. A system is identified by the number at the end of its edge machine names: `prisma-210-1064` and `analyzer-210-1064` are system **1064**. A system's switch and BE logs belong to that system only.

- **Start screen.** The app first asks for a system number and lists the systems in the database. It only opens for a number that has data, and everything you then see is that system's. Switch by clicking the **System** button (the system number) in the header. A link or a refresh that already contains `#sys=1064` opens directly.
- **One database per system:** `<db folder>/<system>/logs.duckdb`, with its parse cache in `<db folder>/<system>/staging/`. The db folder is `[database] folder` in `config.toml`: the network share `\\fcc-server1\d\FCC\14.catalogger\DB`.
  - Opening a system reads only that system's database.
  - Several systems can be open at the same time, in different browser tabs.
  - Loading a system rebuilds only its own (small) database. Only that system is offline meanwhile; the start screen shows it as "being loaded".
- **System settings: `<db folder>/<system>/system.toml`.** Edit it in the Data tab (**System settings**) or by hand; a hand edit shows after a page refresh.

  ```toml
  name = "Site name"     # shown on the start screen and in the header; can be typed instead of the number
  # switch_logs = true   # commented out = automatic: on when switch logs are loaded
  # be_logs = true       # commented out = automatic: on when BE Kubernetes logs are loaded
  ```

  - **Created automatically** the first time the system is listed, after its first load: empty name, both flags automatic.
  - **Automatic flags follow the data.** Load a system's switch or BE logs later, and they show up by themselves.
  - **Set a flag** (tick or untick it in the Data tab and Save, or uncomment it here) and your choice wins:
    - `false` hides that layer everywhere: timeline lanes, filters, the Critical events map and the Report;
    - `true` with no logs loaded shows on the start screen as "none loaded" and in the Report as a warning.
  - **Saving only a name** leaves automatic flags automatic. **Back to automatic** in the Data tab undoes set flags.
  - **Never changed by loads,** so it survives rebuilds.
  - **Edge logs** are always part of a system.
- **The SQL tab** runs against the open system's database. Every table also keeps a `system` column.
- **When loading,** the system number is read from the edge zips themselves (`system_config/<host>_effective_params.yaml`). Load one system per folder. `--system` overrides the detected number. A folder with no edge export (only switch captures or a BE snapshot) is loaded into the system that is open in the app (`--fallback-system` / `--system` on the command line).
- **Loading one system never removes another system's data.**

## Run it

Needs Python 3.12+ with `duckdb` and `pyarrow`. There is no web framework to install.

```powershell
python -m pip install -r requirements.txt
python start.py
```

It finds the address this PC got from the DHCP server, listens only there, and opens the app in your browser. The start-up log shows the address to give other people, e.g. `http://10.50.0.60:8600`. `python backend/server.py` starts the server without opening a browser.

### Settings: `config.toml`

| Setting | Default | Meaning |
|---|---|---|
| `[network] host` | `"dhcp"` | `"dhcp"` (found automatically), `"localhost"`, `"all"`, or a fixed IP |
| `[network] port` | `8600` | |
| `[network] interface` | `""` | Force one network adapter (e.g. `"Ethernet"`) if the PC has several DHCP addresses. `python backend/netinfo.py` lists them and shows which one is picked. |
| `[network] also_localhost` | `false` | Also answer on `http://localhost:8600`. When off, localhost is used only as a stand-in while the PC has no network address; the server moves back to the DHCP address when it returns. |
| `[network] recheck_ip_seconds` | `60` | If the DHCP lease changes the address, the server moves to the new one |
| `[network] allowed_clients` | `["auto"]` | Who may connect: `"auto"` = this PC + the DHCP subnet; add IPs/CIDRs like `"10.50.0.0/16"`; `[]` = everyone. Others get "403 not allowed". |
| `[app] open_browser` | `true` | |
| `[database] folder` | `\\fcc-server1\d\FCC\14.catalogger\DB` | one sub-folder (database + parse cache) per system. A relative path is relative to the project folder |
| `[ingest] default_root` | `''` (empty) | Pre-filled in the Data tab; default for `ingest.py --root`. Empty: the Data tab starts empty and `ingest.py` needs `--root` |

Any setting can be overridden for one run, e.g. `python start.py --host localhost --port 8700`. The Data tab's **Network** section shows the current addresses and allow-list.

Networking notes:
- **Windows Firewall.** The first time, Windows asks whether Python may accept connections; allow it on the private/domain network, or other PCs can't connect.
- **Port already in use.** If the port is taken (for example, a second copy started from PyCharm), the server stops with a clear message. Python's default on Windows would otherwise let two servers share the port silently.
- **How the address is picked.** It prefers the DHCP address on the interface with the default route and skips link-local `169.254.*` addresses. With no DHCP address it falls back to the default-route address and says so in the log.

## What's in the UI

- **Important logs only** (a checkbox next to "Hide known noise" in Timeline, Critical events and Events, and next to "Ignore BIT checks" in the Report; one setting for all of them, remembered per browser)
  - Shows only the key edge services: the detection data path, fiber to alert, plus the Int broker and recorder.
    - On the Int: peripherals, preprocessor, decimator_f16, UDP forwarder sender (or forwarder_analyser on systems without the UDP diode), prp_recorder and RabbitMQ.
    - On the Ana: UDP forwarder receiver, ml_algo_heatmaps, ml_algo_alerts, collector and externalizer.
    - The supervisor's restart lines count for the process they are about, and cold starts and AMQP availability changes always count.
  - On the switches it hides only the tags listed under `[network] hide_tags`: SSH login failures (`SSHD_LOGIN_FAILED`), which are logged as errors but don't affect how the network works.
  - BE logs are not affected.
  - The lists are in `backend/important_services.toml`. Each kind of machine is recognised by its host name, and each service by a pattern, so small naming differences between systems still match.
  - Hovering over the checkbox shows what it keeps on the open system, and which listed services that system doesn't have.
  - An edge machine of an unknown kind keeps all its services.

- **Timeline**
  - One lane per layer, host or component.
  - Bars are warnings and errors (or all log volume) over time.
  - Drag to zoom. Click a bar to open those exact events.
  - **BIT status** strip at the top: the whole edge's built-in-test verdict over time, from `bit_status`'s "Component interrogator / analyzer ok / errors: {codes}" lines (about one per machine every 10 s).
    - **Green:** every verdict in that bar was OK.
    - **Red:** any machine reported BIT errors.
    - **Empty:** no BIT result.
    - Hover for the share of failed results, per machine, and the codes with their meaning. Click to open those BIT lines in Events.
    - Sub-component verdicts such as `optic_data_gatherer` (always 504 on this version) are left out.
    - Read from the `bit_minute` summary table. It is built at the end of every load with the other summaries. A database built before it existed gets it automatically, once, the next time the server starts (seconds). Until then the strip reads the log lines, a few seconds for a week.
- **Critical events**
  - A map of the system in signal order: Edge → Network → Backend.
  - Covers the From – To range at the top of the page, the same range as the timeline: zoom the timeline to narrow it.
  - Each host shows the components that logged errors, or that went silent (logged regularly before the window, nothing during it). Hosts with no logs in the window are marked.
  - Click a layer, host or component to filter the Edge timeline below it to that selection (✕ next to the timeline title clears it). The interrogator card's LR communication errors are logged below ERROR level but count as errors on the map, as on the timeline.
  - **Edge timeline** (below the map): the errors of the Ana / Int machines in the From – To range, in time order (warnings too with *Include warnings*). It follows the map's selection. The lines of the important services (the list above) come first, under ★ Important services, then the other edge services; each part in time order.
    - Repeats of one message on one component collapse into one line ("×N · until …"). The gap is 10 min for a day, longer for longer ranges, at most 2 h. A multi-line report (RabbitMQ crash report, C++ exception) is one line.
    - It follows the **pz-log-investigator** method (`pz-edge-ai/.claude/agents/pz-log-investigator.md`). Each line has a category badge (`backend/investigator.toml`: crash, hardware, network share, AMQP / RabbitMQ, BIT, Telegraf, fiber state, config debt, recovery, noise). Hard breaks are shown in bold.
    - It also shows:
      - process stops and restarts (↻, with exit code and stop reason), a **crash loop** (3+ crashes an hour) and a **cold start** (⏻, 5+ processes started within a minute: reboot or supervisor restart)
      - AMQP availability DOWN / UP (⇅, max retries; the first DOWN of the day is flagged), Smart Recorder Start (several within 10 min = recorder restart loop), and laser-receiver errors with how often they recurred that day
    - Times are UTC, followed by the edge machines' local time (the zone the loader read their logs in).
    - **Click a line for a first root-cause analysis:** everything that happened *upstream* of that service from 15 min before to 5 min after, each with its distance in hops. The dependency graph is `backend/dependencies.toml`, taken from the pz configuration, edge + network only (so the switches and their reboots still show up as upstream causes); services the system doesn't run are skipped.
      - Messages already logged at a similar rate in the hour before are listed as *background* and never taken as the cause.
      - The analysis follows the investigator's steps:
        - **Trigger:** the first new upstream event.
        - **Root cause:** the strongest evidence. Hardware / network share beats a crash or cold start, which beats an error, which beats AMQP stress. Symptoms (BIT, Telegraf, silences) and config debt don't count.
        - **Symptoms**, **Consequence** (services that went quiet, the event itself) and **Recovery** (AMQP UP, BIT ok again, the process started again, the last error, looked for up to an hour after).
        - **Other candidates**, ranked, and the symptoms the root cause can't explain.
        - It is a hint, not a verdict.
      - Restarts of other services on the same machine are listed as "same machine": a client restarting shows up as broker errors.
      - Click a line there to open its raw logs.
    - Read from the `problem_minute` summary table, so it is fast for any range. A database built before this table existed gets it once, when the server starts (about 1–2 minutes).
- **Report**
  - A summary of the problems in the From – To range, for someone who doesn't know the logs. It starts with a verdict (problems found / needs attention / looks healthy) and the state of each layer.
  - Each finding says **what it means** and gives a **suggestion** of what to check, with the machines, components, times and example lines. **Show events** opens its lines; **Show on timeline** zooms to it.
  - Findings come from:
    - rules for known messages in `backend/report_rules.toml` (for example: switch port down, PSU failed, digitizer card, BE container crash loop, process restarts, BIT failures);
    - machines that stopped logging. A stretch in which *no* machine logged is reported once, as probably missing logs or a site-wide outage;
    - components that went silent;
    - error bursts. A burst in several layers at the same time is a warning, with the layer where it started.
  - Layout, top to bottom:
    1. the verdict and the state of each layer;
    2. **BIT** over the whole range, for Int, Ana and the edge as a whole (red when either is red): verdicts with errors, total time red, number of red stretches, the longest red stretch and the error codes. Red = a BIT verdict with errors, as on the timeline's BIT strip; a red stretch goes on over gaps of up to 3 min without a BIT result, and an OK verdict ends it;
    3. **Edge** (always the ★ important services of `backend/important_services.toml`), **Switches** and **BE**, each with its number of critical and error messages, a table per service / switch, the critical and error messages grouped by shape (click one for its lines), and that layer's critical findings. A multi-line report (RabbitMQ crash report, exception dump: lines of one component with the same severity starting in the same second) counts once, as on the Critical events timeline. The interrogator card's LR communication errors count as errors;
    4. **Warnings**: the warning findings, and the warnings no rule explains;
    5. "Worth knowing" and the known-harmless messages (only counted), closed.
  - **Copy as text** gives a plain-text version for a ticket or email.
  - **Export HTML** downloads the report as one standalone `.html` file: the report without "Worth knowing", the harmless messages and the rules footer, plus a **snapshot of the main Timeline** (its current grouping and filters, for the report's range, with the BIT strip) under the header. Styles are inlined, critical findings open, warnings collapsed to one line, in-app buttons removed; it opens in any browser without the server: `catalogger-report-<system>-<from>-<to>.html`.
  - **Important logs only** in the Report leaves out the hidden switch tags (failed SSH logins); the Edge part is the important services either way.
  - **Ignore BIT checks** (here and in Critical events; one setting, remembered per browser, off by default) leaves out the built-in test processes (`bit_status`, `bit_test`, `bit_system`, `*_bit`) and supervisor's lines about them. The report header then shows how many BIT warning/error lines were left out.
  - Reports are cached until the database or the rules file changes. A week of logs takes about 8 s on the largest system.
  - **Teaching it new messages:** add a `[[rule]]` to `backend/report_rules.toml`; the format is explained at the top of the file. The server re-reads the file by itself; just refresh the tab.
- **Events**
  - Filter raw log lines by layer, host, component, severity and text.
  - Click a line to see the ±40 lines around it in the original file.
- **Queries** and **SQL** are hidden from users for now. The code is still there; to bring them back, remove `hidden` from their tab buttons in `ui/index.html` and from `HIDDEN_TABS` in `ui/app.js`.
- **Queries** (hidden)
  - Built-in questions with a simple form, such as "What happened around a moment?", "Top recurring problems", "Components that went silent", "Gaps in the edge chunk stream", "Kubernetes warning events" and more.
  - The backend turns the form into SQL. The generated SQL is shown and can be opened in the SQL tab.
  - Results can be downloaded as CSV.
- **SQL** (hidden)
  - Free read-only DuckDB SQL.
  - Can't write files or reach the network.
- **Data**
  - Load a new site-day folder: parses in the background, then rebuilds the tables.
  - Refresh the summary tables.
  - Lists what's in the database.

### Switch reboots

- **Where they show.**
  - **Timeline:** a dashed ↻ line on the switch rows at each reboot. Hover for the time, the reason and how it was detected.
  - **Critical events map:** each switch shows "Rebooted …" (in the window), "Last boot …", or "No reboot in its logs since …".
  - **Report:** a "Switch reboot" finding. It is critical when nobody asked for the reboot, or the reason is power, a crash or a watchdog; otherwise a warning.
- **Found from two sources** (table `switch_boots`, built with the other summaries; older databases get it once at server start-up):
  1. **The switch log:**
     - the kernel's "Copyright … Juniper Networks" line, `SNMPD_TRAP_COLD_START` and `SYSTEM_OPERATIONAL`, written at boot;
     - `SYSTEM_ABNORMAL_SHUTDOWN`, written at boot when the previous shutdown wasn't clean (reason: "abnormal shutdown (power loss or crash)");
     - `UI_REBOOT_EVENT` / `UI_HALT_EVENT`, "shutdown: reboot" and "System going down", written when a reboot is asked for.

     Signals within 15 minutes of each other count as one reboot.
  2. **Command output in the PuTTY capture**, which gives the exact boot time however long ago it was:
     - `show system uptime`: "System booted: …", plus the switch's own clock ("Current time");
     - `show chassis routing-engine`: "Start time" and "Last reboot reason".
- **Junos keeps only about 1 MB per log file**, plus a few rotated ones (`messages.0.gz` … `.9.gz`). The phone-home DNS errors fill each in a few days, so capture the rotated files too (`show log messages.0.gz` …) to see further back. Older reboots can only be seen through (2).
- **Capture procedure:** in the same PuTTY session as the logs, run on each switch:

  ```
  show log messages | no-more
  show system uptime | no-more
  show chassis routing-engine | no-more
  ```

  For captures that were loaded before these commands were added, load the folder again with **Re-parse everything** ticked.

Hosts' clocks are corrected to UTC. `host_clock` holds the per-host offsets; the switches run about 7.5–8.8 h fast. Click any timestamp in a result table to jump to the timeline ±15 minutes around it.

## Layout

```
backend/
  server.py        HTTP server: JSON API + static UI (stdlib http.server)
  catalog.py       the built-in queries (add new ones here)
  report.py        the Report tab: rules + heuristics -> findings with suggestions
  report_rules.toml  known messages: what they mean, what to check (edit freely)
  sysconfig.py     reads / writes each system's system.toml (name, which kinds of logs it has)
  important.py     the "Important logs only" filter
  boots.py         switch reboots: groups the switch_boots signals into reboots
  important_services.toml  which edge services count as important, per kind of machine (edit freely)
  db.py            read-only DuckDB connection
  config.py        loads config.toml
  netinfo.py       finds the DHCP address (python backend/netinfo.py shows the choice)
config.toml        settings (network, database, ingest)
start.py           start the server + open the browser
ui/                index.html, app.js, charts.js, style.css (plain JS, no build step)
db/
  ingest/ingest.py parse raw logs -> parquet staging -> DuckDB tables
  ingest/parsers.py  one parser per log format (+ credential masking)
  ingest/be_snapshot.py  BE: snapshot folder -> private Elasticsearch on this PC -> restore -> staging
  ingest/be_export.py  BE: restored Elasticsearch index -> parquet (used by be_snapshot.py)
  views.sql        views + stored columns (t, sev, noise); re-run after changing rules
  derived.sql      summary tables the UI reads (activity_minute, bit_minute, switch_boots, component_status, systems)
  example_queries.sql
  data/systems/<n>/ logs.duckdb + staging/ + system.toml for each system (not in git)
docs/LOG_ANALYSIS_REFERENCE.md  everything learned about the system and its logs
maintenance/       maintenance agents (see maintenance/README.md); load_qa/ = weekly parser regression test
.claude/agents/    Claude Code subagent definitions (load-qa-agent)
```

## Adding data

From the **Data** tab, or from the command line:

```powershell
python db/ingest/ingest.py --root "\\10.50.0.38\d\Sites\Panda\operations\2026-11\<day>"
```

**Any folder layout works.** The loader searches the folder and all its sub-folders, and recognises each item by what it contains, not by its name:

| Found | Recognised by |
|---|---|
| Edge export (Ana / Int) | a zip or a folder holding `prisma_logs/` + `system_config/`, with any name, at any depth. Ana vs Int comes from the machine name in `system_config/<host>_effective_params.yaml` (analyzer-… / prisma-…). |
| Raw edge log folder | a copy of an Ana / Int machine's own log folder (not an export): pz log files directly in it, by their names (`supervisor*.log`, `<service>_<version>...log`, `rabbit.log`, `preprocessor/`, ...), with the older days in daily rotation zips (`logs_from_<date>.zip`, `logs_from_<service>.<date>.zip`). Ana vs Int comes from the nearest folder name that says (`logs interrogator`, `logs analyzer`, `Ana`, `INT`), else from the services in it; the machine and system from a `prisma-210-1051` / `analyzer-210-1051` folder in the path (else `--system`). Everything under the folder belongs to that machine. |
| Switch capture | a file that starts with a PuTTY header, with any name (`50.0.0.250`, `50.0.0.250.log`, ...). It may hold the live log (`show log messages`) and older rotated ones (`show log messages.0.gz`, `.1.gz`, ...). Besides the syslog lines, the output of `show system uptime` and `show chassis routing-engine` is read: boot time, reboot reason, switch clock. |
| Pulse alerts | a `*alert*.csv` file |
| Heatmap recordings | an `HM` folder (sub-folders with `*-info.json` + `*.prp2`) |
| BE snapshot | an Elasticsearch snapshot folder (`index.latest` / `index-N` + `indices\`). Read through a private Elasticsearch 8.5.1 that the loader installs once under `es\` (download, about 380 MB), starts on localhost:9250, and stops again (`[be]` in config.toml). Only days not loaded yet, or cut short in an earlier snapshot, are read. |

`--dry-run` lists what was found, the system number, and what would be parsed, without loading anything. If nothing is found, the loader stops with an error and the database is not touched. Unrecognised files are listed as "not recognised".

Notes on adding data:

- **Raw edge log folders** (see the table) hold the same log several times: a folder copied into itself (`logs\` inside the log folder), a day both as a loose file and in its `logs_from_...zip`. Each file is read once, whichever copy or zip it is in: the newest copy of a live log, the largest of a dated one. Loading a later copy of the same machine's folder reads only the new days, and the live logs again if they grew. Old pz file names (`forwarder_11.36.10527.log.2026-01-27`, `collector11.36...`) get the same component names as new ones.
- **`--from` / `--to` (YYYY-MM-DD)** limit a load to the edge log files of those days, by the date in the file name; a live log (no date in its name) is in when it was written to on or after `--from`. Leave them out to load everything. Useful to try a big raw folder (a year of logs) on a few days first.
- **A raw folder that doesn't say its system** (no `prisma-210-<n>` folder in its path): the load stops and the Data tab asks for the system number, pre-filled with the one the logs themselves mention most (pz logs print their machine name), and runs the same load again with it. It never falls back to the system open in the app. Command line: `--system <n>`; the machine names are then taken from the logs too (`prisma-210-1058`).
- **Nothing familiar** in the folder: the loader stops with an error that lists what it looked for and examples of what it found instead; the database is not touched.
- **Only new files are read.** Files already parsed into the system's `staging/` are skipped (`--force` re-parses them).
- **Only new files are added to the database** (`db/ingest/incremental.py`):
  - The new files' lines are appended to `events` with their corrected time, severity and noise flag, and the per-minute summaries are recomputed only for the machines and minutes they cover. The small summary tables are rebuilt.
  - New switch lines are de-duplicated against that switch's existing lines.
  - If a switch's clock correction changes (a newer capture), only that switch's lines are re-timed.
  - A file that was re-parsed has its old lines replaced.
  - `loaded_files` records which parsed files are in the database. A database built before it existed is matched once against its lines (about 25 s for 71 M lines).
  - Adding a few switch captures takes seconds, and a day of edge logs about a minute or two. The system is offline only for that long.
  - Tested against a full rebuild: the resulting tables are identical.
- **Full rebuild:** tick **Rebuild everything** in the Data tab (`--full` from the command line). It recreates the whole database from every parsed file, which takes 10+ minutes for a big system. "Re-parse everything" (`--force`) does it too. It is also used automatically when the database can't be updated in place (first load of a system, or an old database).
- **Same files from a new place are not duplicated.** The cache key is source, host, export name and file, so the same export read from `F:`, from the share, or unzipped (`Ana-extracted_logs_X\`) is not loaded twice.
- **A folder with only switch captures** has no edge export to read the system number from: it is loaded into the system that is open in the app (from the command line: `--fallback-system 1064`).
- **Each switch capture is identified by its file name and capture date**, so a capture of another day with the same name (`50.0.0.250`) is loaded, and the same capture loaded again is not.
- **Switch clock correction** comes from the most recent capture of each switch: the switch's own clock read with `show system uptime` if present, otherwise the last line of the live log (`show log messages`). Dumps of rotated files (`messages.0.gz` ...) end days before the capture and are not used for it.
- **One system per load.** If a folder holds exports of two systems, the loader stops and lists which sub-folder belongs to which, so you can load them separately.
- **Avoiding the database lock.**
  - `--parse-only` parses without touching the database, so it can run while the server is up.
  - `--build-only` adds the new parsed files to that system's database (`--build-only --full`: rebuilds it from all of them). From the command line, that system is unavailable in the app meanwhile; the Data tab handles this for you.
- **Rules changed.** After editing `host_clock`, `sev_of` / `is_noise` in `views.sql`, or `derived.sql`, run `python db/ingest/ingest.py --sql-only`; the Data tab's "Refresh summaries" does the same. Incremental loads use the rules as they were last applied, so apply new rules this way.
- **BE logs** load like the rest (tick "BE (k8s)" in the Data tab). On the command line on its own: `python db/ingest/be_snapshot.py --repo "<BE folder>" --system <n>`, then `ingest.py --system <n> --build-only`. Details: `docs/LOG_ANALYSIS_REFERENCE.md` §7.

### Known limitations / next steps

- **Overlapping exports can duplicate lines.** Two zips that contain the same log file (overlapping date ranges) load it twice. A dedupe step is not built yet.
- **Some built-in queries are slow over a week.** The ones that regex every message take 5–30 s (search text, process restarts, chunk gaps). Materialising chunk events at build time would fix chunk gaps.
- **No login.** Access is limited only by `allowed_clients` (IP address), so keep it as tight as practical.
