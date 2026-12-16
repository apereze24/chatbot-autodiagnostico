-- "Autodiagnóstico · casos en el limbo" (fuente Query Results de Redash).
-- Lista para que supervisión cree a mano los tickets que el autodiagnóstico
-- prometió y no creó. Cruza:
--   query_1289: TICKET_CREATED de los últimos 30 días (etlhub)
--   query_1288: tickets de Redmine (Redshift)
-- Un caso NO está en el limbo si:
--   a) el número que guardó el autodiagnóstico existe en Redmine, o
--   b) hay un ticket AUT del mismo cliente creado entre 30 min antes y 24 h
--      después (el ticket aparece ~1 min después; muchas veces el número no
--      queda guardado en el autodiagnóstico).
-- Los casos más recientes que el último ticket que llegó a la copia de Redmine
-- se excluyen: todavía no se pueden juzgar ("por confirmar").
-- Misma regla que la columna ticket_verificacion del chatbot (redash.py).
WITH tk AS (
  SELECT ticket_ref, ticket_proyecto, ticket_sysbrazo_id, ticket_gaiia_id,
         ticket_create_date
  FROM query_1288
),
corte AS (SELECT MAX(ticket_create_date) AS ult FROM tk),
con_ticket AS (
  SELECT c.autodiagnostico_id
  FROM query_1289 c
  JOIN tk ON tk.ticket_ref = c.ticket_informado
  UNION
  SELECT c.autodiagnostico_id
  FROM query_1289 c
  JOIN tk ON tk.ticket_proyecto = 'AUT'
         AND (tk.ticket_sysbrazo_id = c.sysbrazo_id OR tk.ticket_gaiia_id = c.gaiia_id)
         AND julianday(tk.ticket_create_date) BETWEEN julianday(c.creado_utc) - 30.0/1440
                                                  AND julianday(c.creado_utc) + 1
)
SELECT c.fecha_hora_local                                       AS "Fecha y hora",
       CAST(ROUND((julianday('now') - julianday(c.creado_utc)) * 24) AS INTEGER)
                                                                AS "Horas sin atender",
       c.cliente                                                AS "Cliente",
       c.gaiia_id                                               AS "ID Gaiia",
       c.sysbrazo_id                                            AS "ID Sysbrazo",
       c.telefono                                               AS "Teléfono",
       c.ciudad                                                 AS "Ciudad",
       c.canal                                                  AS "Canal",
       CASE c.causa
         WHEN 'CPE_GPON_POWER_LOW' THEN 'Potencia de fibra baja'
         WHEN 'CPE_STATE_NOT_UP'   THEN 'Módem sin señal de fibra'
         WHEN 'CPE_OFFLINE'        THEN 'Módem desconectado'
         WHEN 'CPE_LOSS_OF_SIGNAL' THEN 'Pérdida de señal'
         WHEN 'TIMEOUT_EXCEEDED'   THEN 'Tiempo de espera agotado'
         ELSE c.causa
       END                                                      AS "Falla detectada",
       c.autodiagnostico_id                                     AS "ID autodiagnóstico"
FROM query_1289 c, corte
WHERE c.autodiagnostico_id NOT IN (SELECT autodiagnostico_id FROM con_ticket)
  AND julianday(c.creado_utc) <= julianday(corte.ult)
ORDER BY c.creado_utc DESC;
