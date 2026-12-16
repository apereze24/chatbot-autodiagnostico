-- Consulta 898 de Redash: "Autodiagnóstico". Fuente: etlhub. La lee el chatbot.
--
-- Lee las tablas EN VIVO (sysbrazo.*, foráneas sobre producción) y no la vista
-- analytics.v_auto_diagnostic_full. Esa vista es materializada y depende de un
-- proceso de refresco del equipo de data; el 15-dic-2026 ese refresco se
-- detuvo y el chatbot quedó mostrando datos de un día antes aunque se pulsara
-- "Actualizar". Leyendo en vivo, "Actualizar" trae el dato al minuto (~26 s).
--
-- Replica la receta de analytics.mv_auto_diagnostic_runs_base, salvo los datos
-- del ticket: la vista los traía de Odoo, y los tickets ahora viven en Redmine
-- (otra base). La app los agrega cruzando con la consulta de tickets de Redmine
-- (queries/tickets_redmine.sql) usando redmine_issue_id y ticket_ref_contexto.
--
-- Se excluye la operación de Argentina (Corrientes). Los autodiagnósticos sin
-- ciudad registrada SÍ se incluyen (la vista los perdía sin querer, porque
-- "!= 'Corrientes'" también descarta los vacíos).

WITH runs AS (
  SELECT r.id, r.client_id, r.source, r.status, r.started_at, r.finished_at, r.created_at,
         lower(r.data->'context'->>'source')            AS ticket_source,
         r.data->>'final_outcome'                       AS final_outcome,
         (r.data->>'repeated_from_limit')::boolean      AS repetido_por_limite,
         r.data->'context'->>'phone'                    AS telefono_contacto,
         -- Ticket que CREÓ el autodiagnóstico (ej. AUT0009546)
         r.data->>'redmine_issue_id'                    AS redmine_issue_id,
         -- Ticket de Odoo (sistema anterior; algunos hasta mediados de sep-2026)
         r.data->>'odoo_ticket_id'                      AS odoo_ticket_id,
         -- Ticket que ya existía y por el que se BLOQUEÓ (ej. INC0123456)
         COALESCE(r.data->'context'->>'ticket_ref',
                  r.data->'context'->>'redmine_ticket_id') AS ticket_ref_contexto
  FROM sysbrazo.auto_diagnostic_runs r
),
fallas AS (
  -- La causa es la del primer paso que falló o se canceló.
  SELECT DISTINCT ON (s.run_id) s.run_id,
         s.details->>'reason' AS failure_reason,
         s.step_name          AS failed_step
  FROM sysbrazo.auto_diagnostic_run_steps s
  WHERE s.status::text IN ('failed', 'canceled')
  ORDER BY s.run_id, s.step_number
),
ciudad AS (
  SELECT DISTINCT ON (client_id) client_id, locality
  FROM analytics.client_address
  WHERE client_id IS NOT NULL
  ORDER BY client_id
)
SELECT r.id, r.client_id, c.full_name AS client_name, c.gaiia_id,
       ca.locality AS nombre_ciudad, r.source, r.status,
       r.started_at, r.finished_at, r.created_at,
       EXTRACT(epoch FROM r.finished_at - r.started_at)::integer AS duration_seconds,
       r.final_outcome, r.repetido_por_limite, r.telefono_contacto,
       f.failure_reason, f.failed_step, r.ticket_source,
       r.redmine_issue_id, r.odoo_ticket_id, r.ticket_ref_contexto
FROM runs r
LEFT JOIN sysbrazo.clients c ON c.id = r.client_id
LEFT JOIN ciudad ca         ON ca.client_id = r.client_id
LEFT JOIN fallas f          ON f.run_id = r.id
WHERE COALESCE(ca.locality, '') <> 'Corrientes';
