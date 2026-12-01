-- Convenience views. Re-run this file any time (idempotent).

-- Normalised severity (DEBUG < INFO < WARNING < ERROR < CRITICAL) used by the UI and the summary tables.
CREATE OR REPLACE MACRO sev_of(level, source, tag) AS
    CASE
        -- Juniper PFE "PHCD_CULR_EASY_PERFORM_ERR" fires every few seconds on all switches (chronic, known noise)
        WHEN source = 'switch' AND tag LIKE 'PHCD_%'   THEN 'WARNING'
        WHEN level IN ('CRITICAL', 'FATAL')            THEN 'CRITICAL'
        WHEN level = 'ERROR'                           THEN 'ERROR'
        WHEN level IN ('WARNING', 'WARN')              THEN 'WARNING'
        WHEN level IN ('DEBUG', 'TRACE')               THEN 'DEBUG'
        WHEN source = 'switch' AND tag IS NOT NULL
             AND regexp_matches(tag, '(ERR|FAIL|DOWN|ALARM)') THEN 'ERROR'
        ELSE 'INFO'
    END;

-- Known chronic noise, hidden by default in the UI (extend this list as you learn the system).
CREATE OR REPLACE MACRO is_noise(source, tag, component, message) AS coalesce(
    (source = 'switch' AND tag LIKE 'PHCD_%')                                   -- Juniper PFE, every few seconds
    OR (component = 'coredns' AND message LIKE '%i/o timeout%'),                -- BE internet DNS lookups (no internet)
    false);

CREATE OR REPLACE MACRO sev_rank(s) AS
    CASE s WHEN 'DEBUG' THEN 0 WHEN 'INFO' THEN 1 WHEN 'WARNING' THEN 2 WHEN 'ERROR' THEN 3 WHEN 'CRITICAL' THEN 4 END;

-- Clock-corrected time, stored on the events table (a join in the view made every query 50x slower).
-- Only rows whose host has a correction (or whose correction changed) are rewritten.
-- After editing host_clock.skew_seconds:  python db/ingest/ingest.py --sql-only
ALTER TABLE events ADD COLUMN IF NOT EXISTS t TIMESTAMP;
UPDATE events e SET t = e.ts_utc + to_microseconds(CAST(coalesce(h.skew_seconds, 0) * 1e6 AS BIGINT))
FROM host_clock h
WHERE e.host = h.host AND e.system = h.system
  AND e.t IS DISTINCT FROM e.ts_utc + to_microseconds(CAST(coalesce(h.skew_seconds, 0) * 1e6 AS BIGINT));
UPDATE events SET t = ts_utc
WHERE (t IS NULL OR t <> ts_utc)
  AND NOT EXISTS (SELECT 1 FROM host_clock h WHERE h.host = events.host AND h.system = events.system);

-- Severity and noise flag, also stored (computing them per query cost seconds). Re-run this file after
-- changing sev_of / is_noise above: only rows whose value changes are rewritten.
ALTER TABLE events ADD COLUMN IF NOT EXISTS sev VARCHAR;
ALTER TABLE events ADD COLUMN IF NOT EXISTS noise BOOLEAN;
UPDATE events SET sev = sev_of(level, source, tag), noise = is_noise(source, tag, component, message)
WHERE sev IS DISTINCT FROM sev_of(level, source, tag)
   OR noise IS DISTINCT FROM is_noise(source, tag, component, message);

-- Every event, with its clock-corrected time `t` (UTC), severity, noise flag and layer.
CREATE OR REPLACE VIEW ev AS
SELECT e.*,
       coalesce(e.extra = 'stdout-echo', false) AS is_echo,
       CASE e.source WHEN 'switch' THEN 'network' WHEN 'be' THEN 'backend' ELSE 'edge' END AS layer
FROM events e;

-- Warnings and worse, across every layer.
CREATE OR REPLACE VIEW problems AS
SELECT * FROM ev
WHERE NOT is_echo   -- supervisor's copies of other components' stdout
  AND sev IN ('WARNING', 'ERROR', 'CRITICAL');

-- Message "shape": numbers / ids / hex masked, so recurring messages group together.
CREATE OR REPLACE MACRO msg_template(m) AS
    regexp_replace(regexp_replace(regexp_replace(left(m, 300),
        '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', '<uuid>', 'g'),
        '0x[0-9a-fA-F]+', '<hex>', 'g'),
        '\d+(\.\d+)?', '<n>', 'g');

-- Edge pipeline chunk flow: every log line that mentions a Chunk(...).
CREATE OR REPLACE VIEW chunk_events AS
SELECT system, t, ts_utc, source, host, component, level, logger,
       TRY_CAST(regexp_extract(message, 'chunk_id=(\d+)', 1) AS BIGINT) AS chunk_id,
       regexp_extract(message, 'prpcast_id=([0-9a-f-]{36})', 1)          AS prpcast_id,
       TRY_CAST(regexp_extract(message, 'chunk_start=([0-9: .-]+)\)', 1) AS TIMESTAMP) AS chunk_start_local,
       message
FROM ev
WHERE source IN ('ana', 'int', 'be') AND NOT is_echo AND message LIKE '%chunk_id=%';

-- BE Kubernetes events (pod restarts, failed probes, back-offs) from the event-exporter.
CREATE OR REPLACE VIEW k8s_events AS
SELECT system, t, ts_utc, level AS type, thread AS reporter,
       regexp_extract(message, '^([^/]+)/', 1)               AS kind,
       regexp_extract(message, '^[^/]+/([^/]*)/', 1)         AS namespace,
       regexp_extract(message, '^[^/]+/[^/]*/(\S+)', 1)      AS object,
       regexp_extract(message, '^\S+ (\w+):', 1)             AS reason,
       regexp_extract(message, '^\S+ \w+: (.*)$', 1)         AS message
FROM ev WHERE source = 'be' AND logger = 'k8s-event';

-- Per-minute event counts per host/component/level: quick heat map of activity.
CREATE OR REPLACE VIEW activity_per_minute AS
SELECT system, date_trunc('minute', t) AS minute, layer, source, host, component, level,
       count(*) AS n, sum(coalesce(repeat_count, 1)) AS n_with_repeats
FROM ev WHERE t IS NOT NULL
GROUP BY ALL;

-- Switch messages, expanded with their "last message repeated N times" follow-ups.
CREATE OR REPLACE VIEW switch_log AS
SELECT system, t, ts_utc, host, file AS capture_file, logger AS process, pid, tag, level, sev, repeat_count, message
FROM ev WHERE source = 'switch';
