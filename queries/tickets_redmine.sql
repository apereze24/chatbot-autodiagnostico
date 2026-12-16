-- Tickets de Redmine para el chatbot de Autodiagnóstico.
-- Fuente de Redash: Datazo Analytics (Redshift), esquema silver_redmine_public.
-- Guardada en Redash como "Autodiagnóstico · tickets Redmine". La app la cruza
-- en Python con la consulta 898 (están en bases distintas: no se pueden unir en
-- una sola consulta).
--
-- Un ticket por fila, de TODOS los proyectos (AUT, INC, IMS, LOS…): el
-- autodiagnóstico crea tickets AUT, pero cuando se bloquea porque el cliente ya
-- tiene un caso abierto, ese caso puede ser de cualquier proyecto.
--
-- Fechas: el silver de Redmine las guarda en UTC, igual que sysbrazo (verificado
-- sobre 1.404 tickets vinculados por número: el ticket aparece ~1 minuto después
-- del autodiagnóstico). La app las pasa a hora de Colombia igual que todo.

WITH cv AS (
  -- custom_values es EAV: una fila por ticket + campo. Si un campo tiene varios
  -- valores, gana el más reciente (mayor id).
  SELECT issue_id, campo, valor FROM (
    SELECT custom_value_customized_id   AS issue_id,
           custom_value_custom_field_id AS campo,
           custom_value_value           AS valor,
           ROW_NUMBER() OVER (PARTITION BY custom_value_customized_id, custom_value_custom_field_id
                              ORDER BY custom_value_id::bigint DESC) AS rn
    FROM silver_redmine_public.custom_values
    WHERE custom_value_customized_type = 'Issue'
      AND custom_value_custom_field_id IN ('134','135','157','177','225','158','181',
                                           '226','160','161','240')
      AND COALESCE(_custom_value_is_deleted, false) = false
      AND custom_value_value IS NOT NULL AND custom_value_value <> ''
  ) x WHERE rn = 1
),
campos AS (
  SELECT issue_id,
    MAX(CASE WHEN campo = '134' THEN valor END) AS gaiia_id,
    MAX(CASE WHEN campo = '135' THEN valor END) AS sysbrazo_id,
    MAX(CASE WHEN campo = '157' THEN valor END) AS equipo_soporte,
    MAX(CASE WHEN campo = '177' THEN valor END) AS equipo_cierre,
    MAX(CASE WHEN campo = '225' THEN valor END) AS categoria_apertura,
    MAX(CASE WHEN campo = '158' THEN valor END) AS subcategoria_apertura,
    MAX(CASE WHEN campo = '181' THEN valor END) AS motivo_apertura,
    MAX(CASE WHEN campo = '226' THEN valor END) AS categoria_cierre,
    MAX(CASE WHEN campo = '160' THEN valor END) AS subcategoria_cierre,
    MAX(CASE WHEN campo = '161' THEN valor END) AS motivo_cierre,
    MAX(CASE WHEN campo = '240' THEN valor END) AS motivo_cancelacion
  FROM cv GROUP BY issue_id
)
SELECT
  i.issue_project_key || LPAD(i.issue_number::varchar, 7, '0')  AS ticket_ref,
  i.issue_project_key                                           AS ticket_proyecto,
  i.issue_subject                                               AS ticket_name,
  t.tracker_name                                                AS ticket_type,
  s.issue_status_name                                           AS ticket_stage,
  s.issue_status_is_closed                                      AS ticket_cerrado,
  i.issue_created_at                                            AS ticket_create_date,
  i.issue_closed_at                                             AS ticket_close_date,
  COALESCE(c.equipo_cierre, c.equipo_soporte)                   AS ticket_team,
  COALESCE(c.motivo_apertura, c.subcategoria_apertura, c.categoria_apertura) AS ticket_opening_reason,
  COALESCE(c.motivo_cierre, c.subcategoria_cierre, c.categoria_cierre, c.motivo_cancelacion) AS ticket_close_reason,
  c.sysbrazo_id                                                 AS ticket_sysbrazo_id,
  c.gaiia_id                                                    AS ticket_gaiia_id
FROM silver_redmine_public.issues i
JOIN silver_redmine_public.issue_statuses s ON s.issue_status_id = i.issue_status_id
LEFT JOIN silver_redmine_public.trackers t  ON t.tracker_id = i.issue_tracker_id
LEFT JOIN campos c                           ON c.issue_id = i.issue_id
WHERE COALESCE(i._issue_is_deleted, false) = false
  AND i.issue_created_at >= '2025-11-01'
  AND i.issue_project_key IS NOT NULL AND i.issue_number IS NOT NULL;
