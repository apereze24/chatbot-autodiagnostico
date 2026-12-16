-- "Autodiagnóstico · candidatos a limbo" (etlhub). Paso 1 de la lista de casos
-- en el limbo: todos los autodiagnósticos de los últimos 30 días que le dijeron
-- al cliente "se creó un ticket" (final_outcome = TICKET_CREATED). La consulta
-- "Autodiagnóstico · casos en el limbo" los cruza con los tickets de Redmine.
-- Fechas *_utc para cruzar; fecha_hora_local para mostrar.
WITH ciudad AS (
  SELECT DISTINCT ON (client_id) client_id, locality
  FROM analytics.client_address WHERE client_id IS NOT NULL ORDER BY client_id
),
fallas AS (
  SELECT DISTINCT ON (s.run_id) s.run_id, s.details->>'reason' AS causa, s.step_name AS paso
  FROM sysbrazo.auto_diagnostic_run_steps s
  WHERE s.status::text IN ('failed', 'canceled')
    AND s.run_id IN (SELECT id FROM sysbrazo.auto_diagnostic_runs
                     WHERE created_at >= NOW() - INTERVAL '30 days')
  ORDER BY s.run_id, s.step_number
)
SELECT r.id                                         AS autodiagnostico_id,
       to_char(r.created_at, 'YYYY-MM-DD"T"HH24:MI:SS') AS creado_utc,
       to_char(r.created_at - INTERVAL '5 hours', 'YYYY-MM-DD HH24:MI') AS fecha_hora_local,
       r.client_id::text                            AS sysbrazo_id,
       c.gaiia_id::text                             AS gaiia_id,
       c.full_name                                  AS cliente,
       r.data->'context'->>'phone'                  AS telefono,
       ca.locality                                  AS ciudad,
       r.source                                     AS canal,
       f.causa, f.paso,
       r.data->>'redmine_issue_id'                  AS ticket_informado
FROM sysbrazo.auto_diagnostic_runs r
LEFT JOIN sysbrazo.clients c ON c.id = r.client_id
LEFT JOIN ciudad ca         ON ca.client_id = r.client_id
LEFT JOIN fallas f          ON f.run_id = r.id
WHERE r.data->>'final_outcome' = 'TICKET_CREATED'
  AND r.created_at >= NOW() - INTERVAL '30 days'
  AND COALESCE(ca.locality, '') <> 'Corrientes';
