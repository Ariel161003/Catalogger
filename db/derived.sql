-- Summary tables the web UI reads (so the timeline / status pages don't scan 71M rows).
-- Rebuilt at the end of every ingest, or alone with:  python db/ingest/ingest.py --sql-only
-- They are materialised from the `ev` view, so after editing host_clock re-run --sql-only.

-- Events per minute per host/component/severity.
-- The *_src views define a summary; the table is filled from them. A load that adds new files recomputes
-- only the hosts and minutes it touched (db/ingest/incremental.py), so keep host and minute in these views.
CREATE OR REPLACE VIEW activity_minute_src AS
SELECT system, date_trunc('minute', t) AS minute, layer, source, host, component,
       sev, noise, count(*) AS n
FROM ev
WHERE t IS NOT NULL AND NOT is_echo
  -- not log activity: values read from the switches' show commands (a boot time can be months old)
  AND coalesce(tag NOT IN ('SWITCH_BOOTED', 'SWITCH_CLOCK'), TRUE)
GROUP BY ALL;
CREATE OR REPLACE TABLE activity_minute AS SELECT * FROM activity_minute_src ORDER BY minute;

-- BIT verdicts per minute: bit_status writes one per machine about every 10 s,
-- "Component interrogator ok" / "Component analyzer errors: {504, 502}". `of` is who the verdict is for
-- (interrogator / analyzer, or a sub-component like optic_data_gatherer). Read by the timeline's BIT strip.
CREATE OR REPLACE VIEW bit_minute_src AS
SELECT system, date_trunc('minute', t) AS minute, host,
       regexp_extract(message, '^Component (\S+)', 1) AS "of",
       count(*) FILTER (regexp_matches(message, '^Component \S+ ok')) AS ok,
       count(*) FILTER (message LIKE '%errors:%') AS bad,
       list(DISTINCT regexp_extract(message, 'errors: \{(.*)\}', 1) ORDER BY regexp_extract(message, 'errors: \{(.*)\}', 1))
           FILTER (message LIKE '%errors:%') AS codes
FROM ev
WHERE component = 'bit_status' AND NOT is_echo AND t IS NOT NULL AND message LIKE 'Component %'
GROUP BY ALL;
CREATE OR REPLACE TABLE bit_minute AS SELECT * FROM bit_minute_src ORDER BY minute;

-- Switch boots: every sign of a Juniper switch starting up or being told to restart. The server groups
-- signals that are close together into one reboot. `kind`: 'booted' (the time it came up) or 'requested'
-- (someone asked it to reboot / halt). Times are clock-corrected like the switch's syslog.
--   * "System booted" / routing-engine "Start time" + "Last reboot reason": from show system uptime /
--     show chassis routing-engine in the PuTTY capture (exact, however old the boot is)
--   * the kernel's "Copyright ... Juniper Networks" line, SNMPD_TRAP_COLD_START, SYSTEM_OPERATIONAL: logged at boot
--   * SYSTEM_ABNORMAL_SHUTDOWN: logged at boot when the previous shutdown was not clean (power loss, crash)
--   * UI_REBOOT_EVENT / UI_HALT_EVENT, "shutdown: reboot", "System going down": a reboot was asked for
CREATE OR REPLACE TABLE switch_boots AS
SELECT DISTINCT system, host, t, kind, how, detail FROM (
    SELECT system, host, t,
           CASE WHEN tag IN ('UI_REBOOT_EVENT', 'UI_HALT_EVENT') OR message ILIKE '%shutdown:%reboot%'
                     OR message ILIKE '%system going down%' THEN 'requested' ELSE 'booted' END AS kind,
           CASE WHEN tag = 'SWITCH_BOOTED' THEN logger
                WHEN tag = 'SNMPD_TRAP_COLD_START' THEN 'SNMP cold start'
                WHEN tag = 'SYSTEM_ABNORMAL_SHUTDOWN' THEN 'abnormal shutdown'
                WHEN tag = 'SYSTEM_OPERATIONAL' THEN 'system operational'
                WHEN logger = '/kernel' OR message ILIKE 'Copyright%Juniper%' THEN 'kernel started'
                ELSE coalesce(tag, logger, 'log') END AS how,
           left(message, 300) AS detail
    FROM ev
    WHERE layer = 'network' AND t IS NOT NULL
      AND (tag IN ('SWITCH_BOOTED', 'SNMPD_TRAP_COLD_START', 'SYSTEM_ABNORMAL_SHUTDOWN', 'SYSTEM_OPERATIONAL',
                   'UI_REBOOT_EVENT', 'UI_HALT_EVENT')
           OR (message ILIKE 'Copyright%Juniper Networks%')
           OR message ILIKE '%shutdown:%reboot%' OR message ILIKE '%system going down%'))
ORDER BY system, host, t;

-- One row per host/component: what it is, when it was last heard from, how noisy it is.
CREATE OR REPLACE TABLE component_status AS
WITH a AS (
    SELECT system, layer, source, host, component,
           min(minute) AS first_seen, max(minute) AS last_seen,
           sum(n) AS events,
           sum(n) FILTER (sev IN ('ERROR', 'CRITICAL')) AS errors,
           sum(n) FILTER (sev = 'WARNING') AS warnings
    FROM activity_minute GROUP BY ALL),
last_err AS (
    SELECT system, host, component, arg_max(left(message, 300), (t, message)) AS last_error, max(t) AS last_error_t
    FROM ev
    WHERE NOT is_echo AND NOT noise AND sev IN ('ERROR', 'CRITICAL')
    GROUP BY ALL)
SELECT a.*, coalesce(a.errors, 0) AS n_errors, coalesce(a.warnings, 0) AS n_warnings,
       l.last_error, l.last_error_t
FROM a LEFT JOIN last_err l USING (system, host, component)
ORDER BY system, layer, host, component;

-- One row per system: what the start screen lists.
CREATE OR REPLACE TABLE systems AS
WITH a AS (
    SELECT system, min(minute) AS first_seen, max(minute) AS last_seen, sum(n) AS events,
           list(DISTINCT host ORDER BY host) FILTER (layer = 'edge')    AS edge_hosts,
           list(DISTINCT host ORDER BY host) FILTER (layer = 'network') AS switches,
           list(DISTINCT host ORDER BY host) FILTER (layer = 'backend') AS backend_hosts
    FROM activity_minute GROUP BY system),
c AS (   -- customer / vertical from the edge effective_params.yaml (system_info block)
    SELECT system,
           any_value(nullif(trim(regexp_extract(content, '\nsystem_info:[\s\S]*?\n\s+customer: *([^\r\n]+)', 1)), '')) AS customer,
           any_value(nullif(trim(regexp_extract(content, '\nsystem_info:[\s\S]*?\n\s+vertical: *([^\r\n]+)', 1)), '')) AS vertical
    FROM config_files WHERE path LIKE 'system_config/%effective_params.yaml' GROUP BY system)
SELECT a.*, c.customer, c.vertical FROM a LEFT JOIN c USING (system) ORDER BY system;
