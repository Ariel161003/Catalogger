# Log Analysis Reference — Prisma site logs (capture 22-11-26)

Reference for analysing the logs of one Prisma system: **network** (Juniper switches) + **edge** (Ana / Int Windows machines running `pz`) + **backend** (BE, k3s + ELK). Written 2026-11-24 from the data in `F:\22-11-26` and from reading (read-only) the repos `C:\Users\arielav\pz`, `C:\Users\arielav\panda-app`, `C:\Users\arielav\linux-infra`.

---

## 1. System map

```
             Int  (prisma-210-1064, "interrogator")                       Ana  (analyzer-210-1064, "analyzer_panda")
  peripherals ─► preprocessor.exe ─► raw Prpcast stream                 udp_forwarder_receiver (+ _combiner, _rabbit_publisher)
                       │                                                          │ re-publishes original routing keys
                       ├─► decimator_f16 ──► Prpcast.*.decimator_f16 ──UDP diode──►├─► ml_algo_heatmaps ─► heatMaps ─► ml_algo_alerts
                       ├─► phase_unwrapper ─► unwrap ─► fiber_inspector            │                         │            │
                       ├─► OTDRX_recorder / OTDRY_recorder                          │   heatmap_recorder_perimiter (.prp2)  │
                       └─► prp_recorder (.prp2 + -info.json)                        │                                      ▼
  udp_forwarder_sender: 20.0.0.1 → 20.0.0.2 : 8200 (data diode)                    collector ─► Mongo Alerts.pulse-alert
  forwarder_analyser: alternative AMQP path local broker → analyzer broker          alert_level_classifier (L1/L2/L3)
                                                                                    externalizer ─► MARS :3010, mapview, bulkAlerts/updateSystemInfo
                                                                                    forwarder_analyser ─► PANDA broker (amqps)
  Both: supervisor (C++ process manager), RabbitMQ (exchange "prisma"), MongoDB, telegraf, bit_status/bit_test/bit_system, backoffice_v2 (nginx + api), fluent-bit

  Network: Juniper switches  AMI = 50.0.0.250   RAM = 50.0.0.252   pele = 50.0.0.254
  Backend: Proxmox → Ubuntu 24.04 VMs → k3s; ELK 8.5.1 in namespace "elk"; Focus Server / Panda BE (code NOT in the repos read)
```

* All pz Python processes talk over RabbitMQ topic exchange **`prisma`**; routing key = `<Type>[.<stream>]`, e.g. `Prpcast.Chunk.decimator_f16`, `Prpcast.Info`, `Prpcast.EndOfTransmission`, `Algorithm.Runinfo`, `Externalizer.Alert`, `*.KeepAlive`, `metric`, `Peripheral.Heartbeat`, `Status.Preprocessor`, `Telegraf.StatusServer`.
* The udp_forwarder maps routing keys to 1-byte indexes from the **sorted** key list — sender and receiver key lists must match.
* Int metrics are forwarded to Ana (`metric-forward`), so Ana's metrics contain both machines.

## 2. Data sources in `F:\22-11-26`

| Folder | Layer | Contents | Notes |
|---|---|---|---|
| `SW-logs\50.0.0.25x.log` | network | PuTTY captures of `show log messages` (+ `messages.0.gz`) | Repeated dumps → duplicates (deduped in DB). Pager residue `---(more N%)---` stripped. |
| `Ana\extracted_logs_2026-11-15_2026-11-22.zip` | edge | `prisma_logs\*`, `event_viewer_logs\*.csv`, `system_config\*`, `metrics\*.zst` | Made by backoffice `log_extraction`. 11 GB zip. |
| `Ana\Alerts.pulse-alert.csv` | edge | Export of Mongo `Alerts.pulse-alert` | Mixed row shapes: L1/L2/L3 level rows + raw internal alerts. |
| `Ana\HM\<uuid>\*.prp2` + `-info.json` | edge | Heatmap recordings (smart_recorder, 1 file/min) | Binary; only metadata loaded. Filenames = local wall time. |
| `Int\extracted_logs_…zip` | edge | same structure as Ana | 9.6 GB zip. |
| `Int\sBench\*.jpg` | — | photos | not loaded |
| `BE\` | backend | **Elasticsearch fs snapshot repository** (`index-145`, `snap-*.dat`, `indices\…`), 6.3 GB | **Partial copy**: repo metadata lists 30 snapshots / 89 indices (2026-08-26 → 11-22) but only snapshots 11-15 → 11-22 and index data for `logstash-logs-2026.11.15` … `.11.22` were copied. Those 8 days are loaded (`source='be'`, 6.79 M events) — see §7. |

Zip member naming: active `<component>_<ver>.log`, rotated `<component>_<ver>.YYYY-MM-DD.log`, older days `logs_from_<component>_<ver>.YYYY-MM-DD\…log` (pz keeps 3 rotated files, then zips). Version here: **11.63.11995**.

## 3. Log formats

| Source | Example | Time zone |
|---|---|---|
| pz Python (most components) | `2026-11-22 00:00:02,358 [DEBUG] [MainThread] pz.collector: msg` (multi-line continuation lines follow) | naive **local** (Asia/Jerusalem) |
| supervisor.log | own lines `… [DEBUG] supervisor: process X facilityState running`; **plus echoes of every child's stdout**, including bare `DEBUG:pz.msgbus:…` fragments glued together without newlines | local |
| preprocessor (C++) | `21/11/26 13:57:08.083 <INFO> [tid=7676] (file.cpp:99) func: msg` — **ms padded to 2 digits only** (`.05` = 5 ms) | local; rotates every 24 h uptime |
| rabbit.log | `2026-11-21 08:21:30.010000+02:00 [debug] <0.27120.436> msg` | explicit offset |
| telegraf.log | `2026-11-22T10:40:18Z D! [plugin] msg` | UTC |
| mongod.log | JSON lines, `t.$date` with offset | explicit offset |
| nginx / rabbit_management access | combined log format, `[15/Nov/2026:00:00:40 +0200]` | explicit offset |
| backoffice_v2_nginx_error.log | `2026/11/25 10:10:51 [error] 6112#16652: *92 msg` (parsed by the pz parser) | local (assumed, like the other edge logs) |
| w32tm_<ver>.log (Windows time service debug log) | **UTF-16LE, no BOM**; `155371 12:36:32.6265562s - ReadConfig: msg`, first number = days since 1601-01-01 | UTC (last line = file mtime) |
| Windows events CSV | `TimeCreated` = `11/19/2026 12:14:40 PM` | local |
| metrics `*.zst` | Influx line protocol, epoch-ns | UTC |
| Junos syslog | `Nov 21 06:00:03  pele phone-home[15838]: PHCD_…: msg`, `last message repeated N times` | **no year, no tz, clock wrong** (see §6) |
| RecordingTimeWatch message text | times rendered in hard-coded Asia/Jerusalem | — |
| `chunk_start=` inside `Chunk(...)` | naive local time | — |

## 4. Key identifiers (for correlation)

| ID | Meaning | Where |
|---|---|---|
| `prpcast_id` | recording UUID = `uuid` in `Prpcast.Info` and `-info.json` | `Chunk(chunk_id=…, prpcast_id=…, chunk_start=…)` in many logs |
| `chunk_id` | sequential per source stream; a jump = data loss or restart | same |
| `algorun_id` | one algorithm run (`Algorithm.Runinfo`) | alerts CSV, collector |
| `alert_id` | int per algorun; key = (`algorun_id`, `alert_id`) | alerts CSV; shovelled to cloud |
| `run.key` | `dove_<COMPUTERNAME>` | alerts CSV |
| host / `site_id` | added by fluent-bit when shipping | cloud logs |
| L1/L2/L3 `_id` like `L1-20261122-155` | alert_level_classifier output | alerts CSV |

## 5. Message dictionary (what common log lines mean)

| Message | Emitted by | Meaning |
|---|---|---|
| `Waiting for PrpMessage: Timeout received, waited for N seconds.` (WARNING) | `pz_core_libs …/mq_source.py:247` in any consumer | no message on the input queue within timeout → upstream stalled / diode down. Very frequent at idle. |
| `RecordingTimeWatch: Invalid recording: … jumped from X to Y` (ERROR) | `pz_core_libs …/recording_time_watch.py:123` | chunk timestamps not continuous (gap / duplicate / backwards). Once per jump. |
| `amqp_queue_declare [passive] failed (amqp: request timed out)` | supervisor QueueMonitor `native\supervisor\messages.cpp:705-750` | broker/connection problem; followed by `AMQP availability UP/DOWN`. Also goes to Windows event log (PZ-supervisor). |
| `Component <x> ok` / `Component <x> errors: {codes}` | bit_status `bit\invokers\telegraf_post_invoker.py:105` | BIT result each loop |
| `Metric not found for BIT: PrometheusFilterArgs(...)` | bit_status | BIT can't find a metric it expects (very frequent on Int) |
| `now is message N … total packets lost: N` / `There is a problem with color … missed packets` | udp_forwarder receiver `_combiner` | UDP diode health; the WARNING = packet loss |
| `Processed queue is full!` | udp_forwarder sender | sender back-pressure |
| `Failed to publish metrics message via AsyncProducer` | udp_forwarder_sender (Int) | metric publish failure |
| `SYS:ON=1` / `Sys is off unexpectedly - closing awg...` / `Timeout exceeded, last good query…` | peripherals | optical box serial control / HW down |
| supervisor `starting` / `restarting <cmd> N time` / `process 'x' stopped, exitCode N` / `held in cooldown` / `stop x: <reason>` / `forcing kill` | `native\supervisor\process.cpp` | process lifecycle. Stop reasons: dependency, keep alive failure (50 s), queue threshold, memory, probe, EOJ. Crash publishes `Supervisor.ProcessCrash`. |
| `process X facilityState S` | supervisor | heartbeat received (`running` / `keep alive`) |
| `client unexpectedly closed TCP connection` / `closing AMQP connection` | rabbitmq | client disconnects (correlate with restarts) |
| `PHCD_CULR_EASY_PERFORM_ERR … Couldn't resolve host name` | Junos phone-home | switch can't reach Juniper cloud — expected on an air-gapped site (no DNS). Noise. |
| `CHASSISD_SNMP_TRAP6 … Power Supply failed` | Junos chassisd (all 3 switches) | PSU 0 failed / unplugged — real HW finding, re-sent hourly. |
| `RPD_RT_TIME_AVRGD_WM_NOTICE` | Junos rpd | routing-table watermark notice; informational |

**BIT severities:** 200 ok; 301/306/401-414 caution (401 = queue filling); 510-514 warning (513 = fiber not healthy); 502 / 504 / 505 fatal (502 data missing in queue, 504 UI not consuming alerts, 505 HW down).

**Alert levels:** alert_level_classifier thresholds (default_config.py:188-212): 6 / 10 alerts in 1 h within 12 m, 3 in 2 h within 18 m.

## 6. Time & clocks — read before correlating anything

* Edge Python/C++/supervisor logs are **naive local time** (Asia/Jerusalem, +02:00 in Nov 2026). The DB converts to UTC.
* **Switch clocks are wrong.** The last syslog line in each capture is hours *after* the PuTTY capture time (operator PC 2026-11-22 ~13:20 local):
  AMI ≈ +8.84 h, RAM ≈ +7.47 h, pele ≈ +7.47 h. No NTP reachable (air-gapped, DNS points nowhere). The DB stores these as **estimates** in `host_clock.skew_seconds`; the `ev` view applies them. Refine if a known cross-layer event (e.g. a link-down on both switch and edge) is found.
* Windows event log shows *"The time service has not synchronized the system time for the last 86400 seconds"* on both edge machines → edge clocks may drift too.
* BE: ES index day = UTC of `@timestamp`; BE NTP source = `analyzer.prismaphotonics.net` (10.50.0.251). Container logs use the CRI timestamp (`@timestamp`, UTC — matches the times printed inside pz-style BE logs, so BE containers run in UTC); host syslog rows use the timestamp inside the syslog line (`+00:00`), not Filebeat's ingest time (~4 s later). `host_clock` skew for `worker-node` / `master-node` = 0.

## 7. Backend (BE) — how its logs are produced and how to read the snapshot

From `linux-infra` (`stacks/logging-stack/…`):
* ELK **8.5.1** (ES, Logstash, Kibana, Filebeat), single node, namespace `elk`.
* Filebeat DaemonSet on k3s nodes: `/var/log/syslog`, `/var/log/auth.log` (`type: syslog`) + container logs via k8s autodiscover → Logstash beats :5044. Logstash also has an `http` :8080 json input for **browser logs** (`source=browser`, `userAgent`, `client_host`).
* Output index `logstash-logs-%{+YYYY.MM.dd}`; template = settings only (dynamic mapping). Expected fields: `@timestamp`, `message`, `source` (filebeat/browser), `host.*`, `log.file.path`, `container.*`, `kubernetes.{namespace,pod.name,container.name,node.name,labels.*}`, `agent.*`, `stream`.
* **No syslog input** → switch syslog and Windows edge logs do **not** reach this ELK. (Edge logs go to AWS OpenSearch via fluent-bit when online.)
* Snapshots: repo `daily-backups` (fs, `/mnt/snapshots` = node `/logs/logstash-backup`, compress=true), SLM `daily-snapshots` at 01:00 UTC, `<daily-snap-{now/d}>`, 30-day retention; Curator deletes old indices above 80 % disk. Exported over Samba share `logs`.
* The BE application code (Focus Server / Panda BE / baby_analyzer) is **not** in `panda-app` (that repo is the PandaApp WPF client, mock Configurator/Worker services, and the Next.js GUI). Its message semantics are still unknown.

**What is actually in the BE logs (8 days, 6.79 M docs):** Kubernetes container logs from 2 nodes (`worker-node` 5.2 M, `master-node` 0.2 M) + host `/var/log/syslog` and `auth.log` (1.37 M, `type: syslog`). Namespaces: `panda` (mongodb, rabbitmq, panda-segy-recorder, panda-focus-server, grpc-server = `baby_analyzer` jobs `grpc-job-*`, orphan-cleanup), `webapp` (alert-manager, alert-monitor, socket-manager, client-api, ui — JSON logs with `appId`, `edgeSystemId`), `monitoring` (telegraf — mostly Influx metric lines, prometheus, grafana), `elk`, `kube-system` (coredns, helm-dashboard), `openebs`, `gpu-operator`, `metallb-system`, `map-server`, `postgres`, `cert-manager`. Host syslog carries `uvicorn` = **backoffice-api** on the BE host (`/api/function/*`, `/api/proxy/*` → Focus Server at `https://10.10.10.100/focus-server`).
* webapp alert-manager reports edge system **`prisma-210-1000`** (`edgeSystemId`, also in its pod name) — the edge machines in this capture are named `prisma-210-1064` / `analyzer-210-1064`. Unclear if 1000 is a site alias or another edge system; BE `grpc-job` `prpcast_id`s (5) do not match any edge `prpcast_id` (55).

**Loading (automatic since 2026-12-06):** point the Data tab's Load (or `ingest.py --root`) at a folder that contains the snapshot folder, with "BE (k8s)" ticked. `db/ingest/be_snapshot.py` then does the steps below by itself. It installs Elasticsearch 8.5.1 once under `es\` (download + sha512 check; settings in `[be]` in config.toml). It starts that ES on `localhost:9250` with an empty data folder and the snapshot folder as a read-only repo. It restores every `logstash-logs-*` day not loaded yet from the newest snapshot holding it, plus any day an earlier snapshot had cut short. If a partial copy can't restore a day, only that day is skipped. It exports each day with `be_export.py`, then stops ES and deletes its data. `<staging>/events/be_manifest.json` records which snapshot each day came from. A folder with no Ana/Int export goes into the system open in the app. Stand-alone: `python db/ingest/be_snapshot.py --repo "<BE folder>" --system <n>`, then `ingest.py --system <n> --build-only`.

**Manual restore + load (how it was done on 2026-11-24, for reference):**
1. Elasticsearch **8.5.1** zip (bundled JDK, `artifacts.elastic.co/downloads/elasticsearch/elasticsearch-8.5.1-windows-x86_64.zip`, 380 MB). Append to `config/elasticsearch.yml`: `network.host: 127.0.0.1`, `discovery.type: single-node`, `xpack.security.enabled: false`, `xpack.ml.enabled: false`, `path.repo: ["F:/22-11-26/BE"]`; heap `-Xms8g -Xmx8g` in `config/jvm.options.d/heap.options`. Start `bin\elasticsearch.bat`.
2. `PUT _snapshot/be {"type":"fs","settings":{"location":"F:/22-11-26/BE","readonly":true,"compress":true}}`
3. `GET _snapshot/be/_all?ignore_unavailable=true` (missing `snap-*.dat` otherwise make it 404).
4. `POST _snapshot/be/daily-snap-2026.11.22-tkcqmrjtt2g-avrxpg-35w/_restore {"indices":"logstash-logs-2026.11.15,…,logstash-logs-2026.11.22","include_global_state":false,"index_settings":{"index.number_of_replicas":0}}` (asking for all 89 fails: their `meta-*.dat` aren't in the copy). ~1 min, 5.3 GB on disk.
5. `python db/ingest/be_export.py --system 1064` (PIT + search_after, 8 processes, ~2 min) → `<db folder>/1064/staging/events/be_<index>.parquet`; then `python db/ingest/ingest.py --system 1064 --build-only` (or a full run) folds them into `events`.

## 8. The DuckDB database

Built by `db/ingest/ingest.py` (parsers in `db/ingest/parsers.py`, views in `db/views.sql`, summary tables in `db/derived.sql`, examples in `db/example_queries.sql`). One database per system: `<db folder>/<system>/logs.duckdb` (`[database] folder` in config.toml). See README for the full CLI.

```powershell
pip install duckdb pyarrow zstandard
python db/ingest/ingest.py --root F:/22-11-26 --workers 24        # parse + load (system number read from the edge zips)
python db/ingest/ingest.py --system 1064 --build-only --full      # rebuild that system's DB from existing parquet staging
python db/ingest/ingest.py --sql-only                             # re-apply views.sql + derived.sql after rule changes
python db/ingest/be_snapshot.py --repo "<BE folder>" --system 1064   # BE snapshot alone (normally part of a --root run, §7)
```
A run with `--root` also loads BE snapshot folders it finds (`--only ...,be`). Days already exported are skipped unless `--force`. BE parquet in `<staging>/events/be_*.parquet` is picked up by every build. If `F:` is not mounted during a build, `source_files`, `config_files`, `alerts`, `prp2_*` and `switch_captures` are left as they were (they're read from `F:`).

**BE mapping in `events`** (`source='be'`, layer `backend`): `host` = k8s node (or syslog hostname), `component` = container name (syslog: process name, e.g. `uvicorn`, `k3s`, `systemd`, `sshd`), `tag` = k8s namespace (syslog: `syslog` / `auth`), `file` = `namespace/pod` (syslog: path), `line_no` = byte offset in the container log, `logger`/`thread`/`level` parsed from pz, rabbit, klog, logfmt, uvicorn, coredns, telegraf, mongod-JSON and webapp-JSON formats, `extra` = JSON `{pod, stream, raw}` (`raw` = original JSON line when the message was extracted from it). Python tracebacks are joined to their record. Telegraf metric lines have `logger='influx-metric'` and no level.

### Tables
| Table | Rows (22-11-26) | Content |
|---|---|---|
| `events` | 71.5 M (ana 32.1 M, int 32.6 M, be 6.79 M, switch 43 K) | every log line/event from all text logs. Columns: `source` (ana/int/switch/be), `host`, `component`, `file`, `line_no`, `ts_logged` + `ts_logged_tz` (as written), `ts_utc`, `level`, `thread`, `logger`, `message`, `tag` (Junos tag / mongo id), `pid`, `repeat_count`, `ts_inferred`, `extra` (`stdout-echo` for supervisor copies; JSON for switch session/dump, mongo attrs) |
| `http_access` | 1.35 M | nginx (backoffice) + RabbitMQ management access logs |
| `win_events` | 13 K | Windows System + PZ-supervisor event logs |
| `alerts` | 14 K | `Alerts.pulse-alert.csv` (times are UTC) |
| `prp2_recordings`, `prp2_files` | 12 / 17 K | heatmap recording metadata |
| `config_files` | 16 | system_config / autocfg / effective params as text (credentials masked) |
| `source_files` | 882 | manifest of every file seen, incl. skipped |
| `host_clock` | 7 | per-host clock correction (edit to re-align) |
| `problem_minute` | ~350 K | WARNING+ lines and supervisor stop/restart lines per minute, host, component and message shape (`tpl`); `subject` = the process a supervisor line is about. Read by the Critical events timeline / RCA drill-in |
| `marker_minute` | small | INFO lines the pz-log-investigator method treats as key events, same columns as `problem_minute` plus `retries`: AMQP availability DOWN / UP, Smart Recorder Start, laser-receiver serial errors (`subject` says which). Read by the Critical events timeline |
| `switch_captures` | 3 | PuTTY capture start times |

### Views
* `ev` — events + corrected time **`t`** (UTC + host skew), `layer` (network/edge/backend), `is_echo`. **Use `ev.t` for all cross-layer work.**
* `problems` — WARNING+ (and switch ERR/FAIL/DOWN/ALARM/TRAP tags), echoes excluded.
* `chunk_events` — lines with `Chunk(...)` (edge + BE grpc jobs), with `chunk_id`, `prpcast_id`, `chunk_start_local` extracted.
* `k8s_events` — BE Kubernetes events (`type` Normal→INFO / Warning→WARNING, `reason`, `kind`, `namespace`, `object`, `message`).
* `activity_per_minute`, `switch_log`; macro `msg_template(message)` masks numbers/uuids for grouping.

### Gotchas
* **Supervisor echoes**: supervisor.log repeats child stdout. ~9.6 M rows are flagged `extra='stdout-echo'`; filter them (`NOT is_echo`) or counts double.
* Switch rows: use `sum(repeat_count)` for true message counts ("last message repeated N times" rows carry the repeated message, tag and level).
* Edge data spans back to 2026-04 in a few files (mongod, rabbit); the main window is **2026-11-14 → 2026-11-22**. Switch logs cover **2026-10-23 → 2026-11-22**.
* **Data location:** the same capture is on the network share `\\10.50.0.38\d\Sites\Panda\operations\2026-11\2026-11-22` (identical layout to `F:\22-11-26`); pass it as `--root` when `F:` is not mounted. The DB was last built from the share on 2026-11-24.
* Credentials in logs (amqps URLs, passwords) are masked at ingest (`***`). Some repos contain plaintext credentials — don't copy them into notes.
* Telegraf metrics (`metrics\*.zst`, ~28 GB compressed in total, mostly `cpu`, `nvidia_smi_process`, preprocessor buffers, msgbus stats, bit-test, peripherals) are **not loaded yet**. Measurements: `msgbus-stats-consumer[-routing-key]` (messages, bytes, per-second, period, jitter), `preprocessor_sinks_buffers`/`_source_buffers`, `peripherals` (temps, laser_power, supply_voltage…), `bit-test`, `component-status`, `system-status`, `fiber-inspector-status`, `*_supervisor`.

## 9. Findings so far (22-11-26 dataset)

* **All three switches** repeat `CHASSISD_SNMP_TRAP6 Power Supply failed` for Power Supply 0 (AMI 717, RAM 497, pele ~195 incl. repeats, hourly through the window) → PSU 0 failed/unpowered on each (or a single-feed install). pele also had PSU 1 `FRU power off` → `Power Supply OK` on 2026-11-04/05.
* Supervisor restarts (11-14 → 11-22): Int `preprocessor` ×9 and `decimator_f16` ×9 (stopped/restarted together), Ana `forwarder_analyser` ×10, BIT processes ×7 each.
* All switches: phone-home DNS failures (expected noise, ~600 K incl. repeats).
* Int: ~430 K `RecordingTimeWatch` errors in OTDRX/OTDRY recorders ("Invalid recording: None") and frequent `Metric not found for BIT` warnings.
* Ana: ~590 K `Waiting for PrpMessage` timeouts in ml_algo_alerts.
* Int supervisor: ~9.7 K `amqp_queue_declare failed (request timed out)` → broker stalls; RabbitMQ shows ~16 K client disconnects on Int, ~13 K on Ana.
* Both edge PCs: Windows time service not synchronised.
* **BE, 2026-11-19 06:00–14:00 UTC:** BE `grpc-server` (`baby_analyzer`, `grpc-job-*` pods in `panda`) shut down ~470 times — `TimeoutError: Grpc server timed out` and `Keepalive timeout … expired` — while RabbitMQ logged ~990 `queue.declare … no queue 'grpc-job-…'` channel errors (jobs consuming queues that were already gone). Biggest BE application incident in the window; other days have 10–80 such shutdowns.
* BE: `filebeat` (elk) in CrashLoopBackOff 2026-11-17 09:48–14:29 UTC (k3s, ~1.3 K log lines); no hour with a visible drop in BE log volume, so probably only one of the two Filebeat pods was affected (not verified).
* BE: CoreDNS `i/o timeout` for internet names (googleapis, skype, segment, elastic telemetry, grafana.com…) ~300 K — browsers/apps on the air-gapped LAN phoning home. Noise; query 11 filters it out.
* BE: recurring k8s `Unhealthy` probe failures (metallb speaker, filebeat, gpu-operator, mongodb, prometheus, metrics-server) — a few per day, see `k8s_events`.
* BE: `event-exporter` "Event discarded as being older then maxEventAgeSeconds" (40 K) and prometheus "samples too old" (20 K) are noise.

## 10. Repo pointers

| Topic | Path |
|---|---|
| pz log format / rotation | `pz_core_libs/log_utils.py:51-89`, `config/configuration/core_config.py:61-63` (pz_core_libs installed at `C:\Users\arielav\virtual-envs\fcc-3.14\Lib\site-packages\pz_core_libs`) |
| process configs / log names | `pz\config\supervisor\sv_modules.py`, `pz\config\autocfg\parameters\{components,roles,verticals}` |
| supervisor | `pz\native\supervisor\{process.cpp,messages.cpp,logger.cpp}`, Windows events `win\system.cpp:919-962` |
| preprocessor logger | `pz\native\pplib\logger.cpp:62-140` |
| udp_forwarder | `pz\microservices\udp_forwarder\{receiver_main,receive,send,common}.py` |
| BIT | `pz\microservices\bit\…` |
| peripherals | `pz\microservices\peripherals\hardware_interface.py` |
| fluent-bit (edge → cloud) | `pz\config\fluent-bit\{fluent-bit.yaml,parsers.conf}` |
| telegraf | `pz\config\telegraf\{telegraf.toml,autocfg_telegraf.py}` |
| cloud shovels | `pz\microservices\pzpy\utils\cloud_shovels.py:93-111` |
| BE ELK | `linux-infra\stacks\logging-stack\{elasticsearch,logstash,filebeat}\…` |
| Edge service dependency graph (used by the RCA drill-in) | `cataloggerackend\dependencies.toml`; sources: `pz\configutocfg\parameters\{components,roles,verticals}`, `pz\config\supervisor\sv_modules.py`, `pz
ative\supervisor\process.cpp:278,354-356,593,608,804` (supervisor `depends` = poll, logs `stop X: dependency violation`) |
| BE sites / IPs / NTP | `linux-infra\sites_manifests\configurations\panda\*.yml`, `ansible\roles\ntp-config` |
| PandaApp client logs | `panda-app\Panda\PandaApp\appsettings.json`, `Services\DownloadService.cs` |
| External (not in repos read): collector, externalizer, alert_level_classifier, perimeter (ml_algo_*), algo_fiber_inspector, pz_pipe, recorder, Focus Server / Panda BE |
