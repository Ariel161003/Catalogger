# Catalogger

A log database plus a web UI for the Panda system. It covers all three layers in one place, on one clock:

| Layer | Source | Where it comes from |
|---|---|---|
| network | Juniper switches (AMI, RAM, pele) | `SW-logs\*.log` PuTTY captures |
| edge | Analyzer (`Ana`) and Interrogator (`Int`) machines | `Ana\extracted_logs_*.zip`, `Int\extracted_logs_*.zip` |
| backend | BE Kubernetes cluster | Elasticsearch snapshot in `BE\`, exported with `be_export.py` |

### Systems

The database can hold several **systems**. A system is identified by the number at the end of its edge machine names: `prisma-210-1064` and `analyzer-210-1064` are system **1064**. A system's switch and BE logs belong to that system only.

- **Start screen.** The app first asks for a system number and lists the systems in the database. It only opens for a number that has data, and everything you then see is that system's. Switch with the **System ▾** button in the header. A link or a refresh that already contains `#sys=1064` opens directly.
- **One database per system:** `db/data/systems/<system>/logs.duckdb`, with its parse cache in `db/data/systems/<system>/staging/`.
  - Opening a system reads only that system's database.
  - Several systems can be open at the same time, in different browser tabs.
  - Loading a system rebuilds only its own (small) database. Only that system is offline meanwhile; the start screen shows it as "being loaded".
- **System settings: `db/data/systems/<system>/system.toml`.** Edit it in the Data tab (**System settings**) or by hand; a hand edit shows after a page refresh.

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
- **When loading,** the system number is read from the edge zips themselves (`system_config/<host>_effective_params.yaml`). Load one system per folder. `--system` overrides the detected number, and `be_export.py --system 1064` is required for BE logs.
- **Loading one system never removes another system's data.**
- **Moving from the older single database.** `python db/ingest/split_by_system.py --apply` moves the old `db/data/logs.duckdb` and its cache into per-system folders (already done here).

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
| `[database] folder` | `db/data/systems` | one sub-folder (database + parse cache) per system |
| `[ingest] default_root` | the share | Pre-filled in the Data tab; default for `ingest.py --root` |

Any setting can be overridden for one run, e.g. `python start.py --host localhost --port 8700`. The Data tab's **Network** section shows the current addresses and allow-list.

Networking notes:
- **Windows Firewall.** The first time, Windows asks whether Python may accept connections; allow it on the private/domain network, or other PCs can't connect.
- **Port already in use.** If the port is taken (for example, a second copy started from PyCharm), the server stops with a clear message. Python's default on Windows would otherwise let two servers share the port silently.
- **How the address is picked.** It prefers the DHCP address on the interface with the default route and skips link-local `169.254.*` addresses. With no DHCP address it falls back to the default-route address and says so in the log.

## What's in the UI

- **Important logs only** (a checkbox next to "Hide known noise" in Timeline, Critical events and Events, and next to "Ignore BIT checks" in the Report; one setting for all of them, remembered per browser)
  - Shows only the key edge services.
    - On the Int: decimator, UDP forwarder sender, peripherals, preprocessor, supervisor, RabbitMQ and the recorders.
    - On the Ana: collector, externalizer, forwarder_analyser, heatmap recorder, ml_algo_alerts, ml_algo_heatmaps, supervisor, RabbitMQ and the UDP forwarder receiver.
  - Switch and BE logs are not affected.
  - The list is in `backend/important_services.toml`. Each kind of machine is recognised by its host name, and each service by a pattern, so small naming differences between systems still match.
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
  - Click a layer, host or component to filter the list below. The list groups the events by message shape; click a row to see the raw lines.
- **Report**
  - A summary of the problems in the From – To range, for someone who doesn't know the logs. It starts with a verdict (problems found / needs attention / looks healthy) and the state of each layer.
  - Each finding says **what it means** and gives a **suggestion** of what to check, with the machines, components, times and example lines. **Show events** opens its lines; **Show on timeline** zooms to it.
  - Findings come from:
    - rules for known messages in `backend/report_rules.toml` (for example: switch port down, PSU failed, digitizer card, BE container crash loop, process restarts, BIT failures);
    - machines that stopped logging. A stretch in which *no* machine logged is reported once, as probably missing logs or a site-wide outage;
    - components that went silent;
    - error bursts. A burst in several layers at the same time is a warning, with the layer where it started.
  - Errors no rule recognises are listed as "without a known explanation". Known-harmless messages are only counted.
  - **Copy as text** gives a plain-text version for a ticket or email.
  - **Export HTML** downloads the report as one standalone `.html` file with **critical findings and warnings only** (no "Worth knowing", unexplained errors/warnings or harmless messages; styles inlined, critical findings open, warnings collapsed to one line until clicked, in-app buttons removed) that opens in any browser without the server: `catalogger-report-<system>-<from>-<to>.html`.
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
  ingest/be_export.py  BE: restored Elasticsearch snapshot -> staging
  views.sql        views + stored columns (t, sev, noise); re-run after changing rules
  derived.sql      summary tables the UI reads (activity_minute, bit_minute, switch_boots, component_status, systems)
  example_queries.sql
  data/systems/<n>/ logs.duckdb + staging/ + system.toml for each system (not in git)
  ingest/split_by_system.py  one-off move from the old single database
docs/LOG_ANALYSIS_REFERENCE.md  everything learned about the system and its logs
maintenance/       maintenance agents (see maintenance/README.md); load_qa/ = daily parser regression test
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
| Switch capture | a file that starts with a PuTTY header, with any name (`50.0.0.250`, `50.0.0.250.log`, ...). It may hold the live log (`show log messages`) and older rotated ones (`show log messages.0.gz`, `.1.gz`, ...). Besides the syslog lines, the output of `show system uptime` and `show chassis routing-engine` is read: boot time, reboot reason, switch clock. |
| Pulse alerts | a `*alert*.csv` file |
| Heatmap recordings | an `HM` folder (sub-folders with `*-info.json` + `*.prp2`) |
| BE snapshot | an Elasticsearch snapshot folder. It is reported but not loaded: it needs the restore + `be_export.py` step. |

`--dry-run` lists what was found, the system number, and what would be parsed, without loading anything. If nothing is found, the loader stops with an error and the database is not touched. Unrecognised files are listed as "not recognised".

Notes on adding data:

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
- **BE logs** need the Elasticsearch restore first; see `docs/LOG_ANALYSIS_REFERENCE.md` §7.

### Known limitations / next steps

- **Overlapping exports can duplicate lines.** Two zips that contain the same log file (overlapping date ranges) load it twice. A dedupe step is not built yet.
- **Some built-in queries are slow over a week.** The ones that regex every message take 5–30 s (search text, process restarts, chunk gaps). Materialising chunk events at build time would fix chunk gaps.
- **No login.** Access is limited only by `allowed_clients` (IP address), so keep it as tight as practical.
