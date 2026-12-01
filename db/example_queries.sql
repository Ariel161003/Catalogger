-- Example queries. Open with:  python -m duckdb logs.duckdb   (or the DuckDB CLI / PyCharm / DBeaver)

-- 1. What is in the database: time range and volume per host/component
SELECT layer, source, host, component, count(*) AS events,
       min(t) AS first_utc, max(t) AS last_utc
FROM ev GROUP BY ALL ORDER BY layer, source, events DESC;

-- 2. Top recurring problems (warnings+) by message shape, per component
SELECT layer, host, component, level, msg_template(message) AS template,
       sum(coalesce(repeat_count, 1)) AS n, min(t) AS first_seen, max(t) AS last_seen
FROM problems GROUP BY ALL ORDER BY n DESC LIMIT 50;

-- 3. Cross-layer timeline around a moment: everything +-2 minutes, all layers, warnings and worse
SET VARIABLE t0 = TIMESTAMP '2026-11-19 10:14:40';   -- UTC
SELECT t, layer, host, component, level, left(message, 200) AS message
FROM problems
WHERE t BETWEEN getvariable('t0') - INTERVAL 2 MINUTE AND getvariable('t0') + INTERVAL 2 MINUTE
ORDER BY t;

-- 4. Error bursts: minutes where a component logged far more errors than usual
WITH m AS (
    SELECT date_trunc('minute', t) AS minute, host, component, count(*) AS n
    FROM problems WHERE level IN ('ERROR', 'CRITICAL', 'FATAL') GROUP BY ALL),
s AS (SELECT host, component, median(n) AS med FROM m GROUP BY ALL)
SELECT m.*, s.med FROM m JOIN s USING (host, component)
WHERE n >= 10 * greatest(s.med, 1) ORDER BY n DESC LIMIT 50;

-- 5. For every switch problem, what did the edge machines report in the same minute?
SELECT date_trunc('minute', s.t) AS minute, s.host AS switch, s.tag, any_value(s.message) AS switch_msg,
       count(e.*) AS edge_problems, list(DISTINCT e.component) AS edge_components
FROM switch_log s
LEFT JOIN problems e ON e.layer = 'edge' AND date_trunc('minute', e.t) = date_trunc('minute', s.t)
WHERE s.tag IS NOT NULL AND s.tag NOT LIKE 'PHCD_%'
GROUP BY ALL ORDER BY minute;

-- 6. Edge pipeline: gaps in the chunk stream (chunk_id jumps) per component
SELECT * FROM (
    SELECT source, component, prpcast_id, t, chunk_id,
           chunk_id - lag(chunk_id) OVER w AS step,
           t - lag(t) OVER w AS dt
    FROM chunk_events
    WINDOW w AS (PARTITION BY source, component, prpcast_id ORDER BY t))
WHERE step > 1 OR dt > INTERVAL 10 SECOND
ORDER BY dt DESC LIMIT 50;

-- 7. Supervisor/process restarts
SELECT t, host, left(message, 200) AS message FROM ev
WHERE component = 'supervisor' AND logger = 'supervisor'
  AND regexp_matches(message, '^(starting|restarting|stop |process ''.*'' stopped|.*cooldown|.*forcing kill)')
ORDER BY t;

-- 8. Alerts (pulse export) per hour by level, next to edge errors per hour
SELECT date_trunc('hour', alert_time) AS hour, alert_level, count(*) AS alerts
FROM alerts WHERE alert_level IS NOT NULL GROUP BY ALL ORDER BY hour;

-- 9. Windows event log: errors on edge machines
SELECT t.ts_utc, host, provider, event_id, level, left(message, 200) FROM win_events t
WHERE level IN ('Error', 'Critical', 'Warning') ORDER BY ts_utc;

-- 11. BE: real errors per namespace/container (coredns internet-lookup timeouts filtered out)
SELECT tag AS namespace, component, level, msg_template(message) AS template, count(*) AS n, min(t), max(t)
FROM problems
WHERE layer = 'backend' AND level IN ('ERROR', 'CRITICAL', 'FATAL')
  AND NOT (component = 'coredns' AND message LIKE '%i/o timeout%')
GROUP BY ALL ORDER BY n DESC LIMIT 40;

-- 12. BE: Kubernetes warning events (failed probes, back-offs, kills)
SELECT reason, namespace, regexp_replace(object, '-[a-z0-9]{5,10}(-[a-z0-9]{4,5})?$', '') AS workload,
       count(*) AS n, min(t) AS first, max(t) AS last, any_value(message) AS example
FROM k8s_events WHERE type = 'WARNING' GROUP BY ALL ORDER BY n DESC;

-- 13. All three layers side by side, per hour: problems per layer
SELECT date_trunc('hour', t) AS hour,
       count(*) FILTER (layer = 'network') AS network,
       count(*) FILTER (layer = 'edge')    AS edge,
       count(*) FILTER (layer = 'backend' AND component <> 'coredns') AS backend
FROM problems WHERE t >= TIMESTAMP '2026-11-15' GROUP BY ALL ORDER BY hour;

-- 10. Fix a drifting clock (example: a switch that is 3h ahead) - all views follow
-- UPDATE host_clock SET skew_seconds = -3*3600, note = 'measured vs PuTTY capture' WHERE host = 'RAM';
