# CLAUDE.md — Chatbot de Autodiagnóstico

## Qué es
Chatbot de IA, uso interno, que responde **preguntas libres** en español sobre el
proceso de **Autodiagnóstico** (diagnóstico del módem wifi del cliente) con cifras
y gráficos. Usuario (aperez@fibrazo.com) **no técnico** → explicar simple, paso a paso.

## Cómo funciona (arquitectura actual)
1. **Fuente de datos: Redash, dos consultas guardadas** que `redash.py` cruza
   en Python (están en bases distintas). Botón **"Actualizar"** las refresca.
   - **898 "Autodiagnóstico"** (etlhub; SQL en `queries/autodiagnostico_898.sql`).
     Lee las tablas **en vivo** `sysbrazo.*`. Antes leía la vista materializada
     `analytics.v_auto_diagnostic_full`, cuyo refresco (del equipo de data) se
     detuvo el 15-dic-2026 y dejó el chatbot un día atrás aunque se pulsara
     Actualizar. En vivo tarda ~26 s y trae el dato al minuto. Programada cada hora.
   - **1288 "Autodiagnóstico · tickets Redmine"** (Datazo Analytics, Redshift,
     esquema `silver_redmine_public`; SQL en `queries/tickets_redmine.sql`;
     se puede cambiar con `REDASH_QUERY_ID_TICKETS`). Un ticket por fila, todos
     los proyectos desde nov-2025. Estructura de las tablas en
     `Manual de tablas botmaker/redmine_silver_tablas.md`.
   - **Cruce (`_cruzar_tickets`)**: 1) `redmine_issue_id` (ticket AUT que creó el
     autodiagnóstico); 2) `ticket_ref_contexto` (caso abierto por el que se
     bloqueó, de cualquier proyecto); 3) solo para `TICKET_CREATED` sin número:
     ticket AUT del mismo cliente (sysbrazo id = cf 135, o gaiia = cf 134) creado
     entre −30 min y +24 h. El 3 hace falta: ~2/3 de los tickets SÍ se crean pero
     el número no queda guardado en el run. El ticket aparece ~1,4 min después.
   - **Fechas de Redmine: UTC igual que sysbrazo, sin desfase.** (Se creyó ver
     +5 h y era un error de análisis: las fechas de los runs ya venían
     normalizadas a hora local.)
   - `ticket_verificacion` (solo `TICKET_CREATED`): Ticket creado / **Sin ticket
     en Redmine** (= "limbo": se le dijo al cliente que había ticket y no existe)
     / Por confirmar (más nuevo que el último ticket que llegó a la copia) /
     Ticket en Odoo (no verificable) (antes de `INICIO_REDMINE` = 3-sep-2026, o con `odoo_ticket_id`,
     cuando los tickets iban a Odoo).
   - Medido 16-dic-2026: 146 casos en el limbo en 21 días (~7/día), casi todos
     portal y con falla `CPE_GPON_POWER_LOW` / `CPE_OFFLINE`. Es un fallo del
     sistema del autodiagnóstico (no crea el ticket), no de la app.
   - La alerta llama `obtener_datos(con_tickets=False)`: no necesita Redmine.
   Respaldo: si Redash no está configurado, usa `autodiagnosticos.xlsx` (ejemplo).
2. **Cerebro IA (`ai_analyst.py`, text-to-SQL):** la IA lee el esquema real del
   DataFrame (columnas/valores detectados dinámicamente), traduce la pregunta a
   SQL DuckDB de solo lectura, se valida (candado anti-escritura), se ejecuta, y la
   IA redacta la respuesta. El número SIEMPRE sale de los datos; la IA no lo inventa.
3. **Proveedor de IA (`llm.py`, intercambiable):** Google Gemini o Claude, según la
   clave presente. Gemini auto-detecta un modelo disponible en la cuenta.
4. **App (`app.py`, Streamlit):** filtros laterales + botón actualizar, y el
   contenido en **dos pestañas** (`st.tabs`): "Chat" y "Termómetro por hora".
   El historial guarda resultados para no re-llamar la IA en cada rerun.
   Ojo: `st.tabs` renderiza ambas pestañas en cada rerun (son pestañas de
   cliente), así que el dashboard se recalcula siempre; son milisegundos.
   `st.chat_input` va DENTRO de la pestaña del chat (soportado desde Streamlit
   1.42): al anidarlo queda en línea en vez de anclado al pie, que es lo que se
   quiere para que no aparezca flotando sobre el dashboard.
5. **Termómetro (`termometro.py`):** dashboard de la segunda pestaña, con los
   autodiagnósticos por hora del día elegido y alerta cuando el volumen se sale
   de lo normal. Tiene su propio selector de día y hereda los demás filtros de la
   barra lateral (`aplicar_filtros(..., incluir_fecha=False)`), porque siempre
   muestra un día completo hora por hora.
   - Estructura: fila superior (día, cifra del día, semáforo + medidor), fila de
     4 cifras, y abajo el gráfico de 24 horas (2/3) junto al detalle de los picos
     (1/3). `_analizar()` hace el cálculo y `render()` solo presenta.
   - Cada hora muestra su barra Y una marca gris en su valor habitual, así se ve
     hora por hora si el día va por encima o por debajo. La escala incluye lo
     habitual para que la marca siempre quepa; es lineal a propósito (en un día
     de falla masiva el resto del día se ve diminuto, y eso es el mensaje).
   - "Lo habitual" = **mediana** de esa misma hora en los 14 días anteriores
     (mediana y no promedio para que un día de falla masiva no desactive la
     alerta las dos semanas siguientes).
   - Una hora se marca 🔥 si cumple dos condiciones: (1) al menos **el doble** de
     lo habitual de esa hora, con piso de 5 casos —el mínimo es proporcional a
     la hora, no fijo, así la madrugada no queda ciega—; y (2) fuera del ruido
     de esa hora: mediana + 3,5 × max(MAD, √mediana). El piso de raíz cuadrada
     es la clave de la madrugada: donde lo habitual es 1 caso, la MAD vale 0 y
     sin ese piso cualquier 2 dispararía alerta.
   - Frecuencia medida sobre 90 días reales: 65 horas marcadas, alguna alerta
     en 39% de los días. (La versión previa, ≥2,5× con piso fijo de 20, daba 39
     horas / 23% de días pero era ciega en la madrugada.) Para bajar el ruido,
     el dial es `K_DISPERSION` (con 4 → 32% de días).
   - **Por qué pasó:** al marcar una hora, el panel muestra tres repartos de esa
     hora —**causa** (`failure_reason`), **canal** (`source`) y **ciudad**
     (`nombre_ciudad`)— cada uno comparado con su peso habitual a esa misma hora,
     y resalta con ↑ lo que creció. Umbrales: una causa se señala si es ≥50% de
     los casos con ≥10 casos; canal y ciudad, si son ≥40% con ≥5 casos. En todos
     los casos se exige además haber crecido (≥1,5× su peso habitual o +15
     puntos), porque `portal` es el 90% del tráfico y ser mayoría no explica nada.
   - La ciudad es la dimensión que más discrimina: concentración en una ciudad =
     evento de red local; reparto normal = problema transversal del sistema. Ver
     el análisis de los dos picos grandes en `conocimiento.md`.
   - El último día con datos está en curso, así que se compara solo el tramo de
     horas ya transcurrido (si no, un día a medias parecería una caída).

6. **Alerta (`alertas.py` + `.github/workflows/`):** revisa **cada 2 minutos**
   (disparada desde **cron-job.org** vía `workflow_dispatch`; ver abajo) las
   **últimas 6 horas completas más la hora en curso**, leyendo las tablas **en
   vivo**, y avisa cada vez que encuentra un pico, por
   **Google Chat** (`CHAT_WEBHOOK_URL`) y/o correo. Corre en **GitHub Actions**,
   no dentro de la app: una app de Streamlit solo se ejecuta cuando alguien tiene
   la página abierta, así que no puede vigilar nada por su cuenta.
   - **Avisa sin esperar a que la hora cierre** (`ALERTA_HORA_EN_CURSO`, por
     defecto encendido). Comparar una hora a medias contra la mediana de esa
     hora COMPLETA parece injusto, y por eso es seguro: si a los 20 minutos ya
     lleva el doble de lo que suele haber en 60, el pico es un hecho y solo
     puede crecer. Nunca dispara de más por mirar datos parciales; antes
     siempre disparaba tarde. El aviso dice "hora en curso" y da el minuto de
     corte, para que nadie lea la cifra parcial como el total.
     Solo se avisa UNA vez por hora: si se avisó en curso, al cerrar no se
     repite (la lista de horas avisadas no distingue parcial de completa).
   - **El cron de GitHub NO sirve como reloj, y está medido.** Configurado
     cada 10 min, GitHub lo ejecutó 4–7 veces al día (mediana 262 min entre
     corridas, huecos de hasta 10 h). El 30-oct-2026 eso dejó sin avisar el pico
     de las 05:00 y avisó el de las 06:00 a las 12:58. Ningún ajuste de código lo
     arregla. Por eso el disparador principal es **externo**: cron-job.org llama
     cada 2 min a la API `…/actions/workflows/alerta-autodiagnostico.yml/dispatches`
     con un token fine-grained (solo *Actions: write* en este repo). Las
     peticiones `workflow_dispatch` GitHub sí las atiende al instante. El
     `schedule` queda solo como respaldo. Pasos en `ALERTA-CORREO.md`; el token
     vence, ver `MANTENIMIENTO.md`. Hogar ideal a futuro: un cron en un servidor
     de TI corriendo el mismo `python alertas.py`.
   - **Lee en vivo, no la vista materializada.** La consulta guardada del chatbot
     lee `analytics.mv_auto_diagnostic_full` (materializada, ~30 min de atraso
     medido). La alerta corre SQL directo (`redash.consultar_sql`, fuente
     `REDASH_DATA_SOURCE_ID=4`, etlhub) sobre las tablas foráneas `sysbrazo.*`,
     que leen producción al instante. En dos pasos, para no cargar producción:
     `CONSULTA_FECHAS` (~3 s, solo `started_at`) en cada corrida, y
     `CONSULTA_DETALLE` (~14 s, con causa/ciudad/canal) **solo si hay pico**. El
     detalle replica exactamente `analytics.mv_auto_diagnostic_runs_base`
     (ciudad = `client_address.locality`; causa = `details->>'reason'` del primer
     paso failed/canceled de `auto_diagnostic_run_steps`); verificado registro a
     registro sobre 14 días: 100% de coincidencia. Si la lectura en vivo falla,
     cae a la consulta guardada (`_plan_b`) en vez de quedarse ciega.
     Reproducir un día viejo (`--dia/--hora`) usa la consulta guardada, porque
     la consulta en vivo solo trae 17 días.
   - Detección medida contra el 30-oct real: con dato en vivo la regla detecta
     el pico de las 05:00 a las 05:36 (empezó ~05:30) y el de las 06:00 a las
     06:04. La regla nunca fue el problema.
   - **Pruebas de carga excluidas** (`source = 'load_test'`): en `redash._normalizar`
     (chatbot, termómetro y plan B) y en las consultas en vivo. El 30-oct hubo
     una de 500 corridas que salió como "pico" de las 09:00.
   - La memoria de avisos (`actions/cache`) se guarda solo si cambió: con
     corridas cada 2 min, guardarla siempre crearía ~720 copias al día.
   - **Antes: el cron cada 10 min "debía" hacer inmediato el aviso** (no lo
     hizo, ver arriba). Nota histórica del razonamiento:
     Revisar la hora en curso no sirve de nada si el programa solo se despierta
     una vez por hora: en el peor caso seguía tardando ~74 min en avisar de un
     pico que arrancó al principio de su hora (simulado). Con el cron cada 10
     min, el peor caso baja a ~24 min y el promedio a ~20 — el piso real son
     los ~15 min que tarda el dato en llegar a Redash, que esto no puede
     acortar. `timeout-minutes` bajó de 15 a 5: con corridas cada 10 min, una
     que se cuelga bloquearía varios ciclos seguidos (`concurrency` las hace
     esperar en fila, no las corre en paralelo).
   - (Histórico) **Costo con la versión anterior: 6× más refrescos forzados de Redash por hora** (uno por
     corrida, `ALERTA_REFRESCAR_REDASH=1` por defecto), porque cada corrida
     dispara una ejecución nueva de la consulta contra la base de producción,
     no solo lee el caché. Antes era 1 corrida forzada por hora; ahora son 6.
     Si Redash o la base empiezan a notarlo, la palanca es espaciar el cron
     (por ejemplo cada 15 min) antes que volver a la revisión horaria.
   - **Repasa la ventana completa a propósito, no una sola hora.** Antes miraba
     solo la última hora completa y luego avanzaba sobre un puntero guardado; las
     dos versiones perdieron alertas reales, porque el atraso con que llega el
     dato de Redash varía y porque el puntero se puede perder. Regla de diseño:
     **la memoria no debe decidir si la alerta funciona**, solo si repite.
   - Usa la misma regla que el dashboard (`analisis.py`), por eso la refactorización.
   - `requirements-alertas.txt` es una lista aparte con solo 3 librerías: la
     alerta no necesita Streamlit ni la IA, y así cada corrida horaria tarda
     ~15 s de instalación en vez de ~90 s (cabe en la capa gratuita).
   - **Fuerza un refresco de Redash** (`ALERTA_REFRESCAR_REDASH=1`). Es
     indispensable: la consulta está programada para recalcularse **una vez al
     día** (05:15 UTC), así que el resultado en caché puede tener 12+ horas de
     atraso. Forzando la corrida el dato llega con ~15 min de atraso, y tarda
     ~25 s. Por lo mismo, el botón "Actualizar datos" de la app también fuerza
     el refresco.
   - Si el dato viene con más de `ALERTA_MAX_ATRASO_HORAS` (6) de atraso, no
     envía: sería avisar de algo ya pasado.
   - **Vigilancia de frescura (`vigilar_frescura`)**: avisa UNA vez al empezar y
     otra al normalizarse (memoria `frescura_avisados`). (a) Sin autodiagnósticos
     nuevos >2 h entre 6 y 22 h (p99 diurno de huecos = 22 min; de noche no se
     vigila). (b) Copia de Redmine (silver) sin tickets nuevos >4 h entre 7 y 20 h,
     consultada a Redshift cada 15 min; si se atrasa, el "limbo" se infla en
     falso. Solo corre con la lectura en vivo, no con el plan B.
   - **Regla de mensajes: un aviso por hora con pico + un resumen al cierre.**
     La hora con pico se avisa UNA vez, al detectarse. Cuando termina (3 min de
     margen), sale UN mensaje de cierre con el total final de la hora, y nada
     más sobre esa hora. La memoria guarda `avisadas` y `cerradas`.
     Error real del 5-nov-2026: `revisar_hora` devolvía `0` en vez de
     `"avisado"` al entregar, así que la hora nunca quedaba marcada; con el
     disparador cada 2 min el mismo pico se avisó decenas de veces. Antes no se
     notaba porque GitHub corría la alerta ~5 veces al día.
   - **Sin anti-spam, a propósito.** Cada hora en alerta se avisa por separado:
     en una falla que escala, cómo crece hora a hora es información. Hubo una
     regla que silenciaba horas seguidas y causó una falla real (28-ago-2026:
     silenció un pico de 43 casos por contarlo como "segunda hora" de una racha
     cuyo primer aviso nunca salió). No reintroducirla. Lo único que evita
     repetir es la lista de horas ya avisadas, que es otra cosa.
   - El asunto sí distingue "Pico" de "Sigue el pico · 3ª hora seguida", como
     contexto para quien lo lee.
   - `.alerta_estado.json` guarda la **lista de horas ya avisadas** (no un
     puntero); en Actions se conserva con `actions/cache`. Si esa caché no
     restaura, el peor caso es repetir un aviso reciente, nunca callarlo.
   - Probar sin enviar nada: `python alertas.py --dia 2026-08-21 --hora 8 --prueba`
     (escribe `alerta_prueba.html`). Sin `SMTP_CLAVE` nunca envía.
   - Comprobar credenciales: `python alertas.py --probar-envio --solo-a x@y.com`
     manda un aviso corto de confirmación por todos los canales configurados.
     `--solo-a` existe para no dispararle al equipo entero mientras se configura.
   - Reproducir un pico conocido: `--dia AAAA-MM-DD --hora H`, o los campos
     `dia`/`hora` al lanzar el workflow a mano. No toca la memoria.
   - **Guía para el usuario en `ALERTA-CORREO.md`** (paso a paso, sin tecnicismos:
     contraseña de aplicación, secrets de GitHub, cómo verificar). Si cambia algo
     de la configuración, actualizar ese archivo también.

**Zona horaria:** Redash entrega `started_at` y compañía en **UTC**;
`redash.py` las pasa a hora de Colombia (UTC−5) al normalizar. Sin eso, el pico
de las 6 p.m. aparecía a las 11 p.m. Se puede ajustar con `HORAS_UTC_A_LOCAL`.

## Configuración (`.env` local / Secrets en Streamlit Cloud)
- IA: `GEMINI_API_KEY` (o `ANTHROPIC_API_KEY`). Opcional `GEMINI_MODEL` / `LLM_PROVIDER`.
- Redash: `REDASH_URL`, `REDASH_QUERY_ID`, `REDASH_API_KEY` (de usuario: la app
  y la alerta corren consultas en etlhub y Redshift). Opcional
  `REDASH_QUERY_ID_TICKETS` (por defecto 1288). Si data rota las llaves, hay que
  cambiarla en `.env`, Secrets de Streamlit y secret de GitHub.
- Nunca poner claves en el código ni en el chat. `.env` está en `.gitignore`.

## Filtros del chatbot (barra lateral)
Estado del ticket (stages), Canal (Portal/Whatsapp/Sysbrazo), Fecha inicio, Hasta,
Ciudad. Botón "Actualizar". Se detectan por nombre de columna automáticamente
(`buscar_columna`), así que se adaptan a lo que devuelva la consulta de Redash.

## Ejecutar y publicar
- Local, para el usuario: doble clic en **`Abrir chatbot.bat`** (hace el `cd` a la
  carpeta y lanza streamlit; deja una ventana de consola abierta que es el motor).
  Ojo al editar ese .bat: cmd.exe rompe los bloques `if (...)` y los `echo` que
  contengan paréntesis, por eso usa `goto` en vez de bloques.
- Local, por terminal: `.venv\Scripts\streamlit run app.py`
  (`streamlit.exe` no se puede abrir con doble clic: necesita el argumento `run app.py`.)
- Publicado: GitHub `apereze24/chatbot-autodiagnostico` → Streamlit Cloud.

## Contexto del negocio (resumen)
- Canales/orígenes del autodiagnóstico: **Portal, WhatsApp (Botmaker), Sysbrazo**.
  Hallazgo: la tabla base de runs contiene los 3 orígenes (Portal ~66k, WhatsApp
  ~4k, Sysbrazo ~425).
- Resultado del proceso (status del run): finished→Completado, failed→Fallido,
  canceled→Escalado (=generó ticket). Estados ampliados en el tablero real:
  Creado, En curso, Demorado, Finalizado, Fallido, Cancelado, Pausado, Error.
- Si escala, el ticket vive en **Redmine** desde el 3-sep-2026 (antes en Odoo,
  ya no conectado). Proyecto `AUT` = tickets del autodiagnóstico. Estados:
  Nuevo / En curso / Cerrado (resuelto) / Cancelado. Equipo: NOC, Instalaciones y
  Mantenimiento (=OPS), Customer Experience (CX), Planta externa. NET Operations
  es distinto a NOC.
- Pendiente que definirá la consulta de Redash: para runs fallidos/escalados,
  reflejar si pasó a ticket, qué pasó, cuánto tardó en resolverse y qué equipo lo
  gestionó.

## Estado del proyecto
- [x] Prototipo IA de preguntas libres funcionando (Gemini), publicado en Streamlit.
- [x] Fase 2: datos reales vía **API de Redash** (82.623 filas, 29 columnas).
- [x] Filtros ajustados a los valores reales (directriz, estado, canal, ciudad, fecha).
- [x] Termómetro de actividad por hora, con alerta de picos y explicación por
  causa/canal/ciudad, en su propia pestaña.
- [x] Alerta al equipo de CX corriendo en GitHub Actions cada hora. Detecta bien
  (verificado con picos reales); el problema ha sido **por dónde avisar**.
- [~] **Canal de aviso: sin resolver al 27-ago-2026.** Historia, para no repetirla:
  Workspace de Fibrazo tiene bloqueadas las contraseñas de aplicación en las
  cuentas de la empresa, así que se probó con un Gmail personal. Google lo tumbó
  en cuatro días con tres errores distintos: `535 BadCredentials`, cuenta
  suspendida por política ("bot que envía mensajes") y `534 WebLoginRequired`.
  **Conclusión: una cuenta personal de Gmail NO sirve para envío automático; no
  hay configuración que lo arregle.** En el camino se perdió una alerta real (el
  pico del 26-ago 08:00, con los pings fallando al 41% cuando lo habitual es 1%).
  - Solución implementada y lista: **webhook de Google Chat**
    (`CHAT_WEBHOOK_URL`). Es la vía que Google provee para bots, no necesita
    credenciales de correo ni DNS, no cae en spam y queda dentro del Workspace.
    Falta que el usuario cree el espacio y el webhook.
  - Los canales son independientes: basta que uno entregue. Si uno falla y el
    otro entrega, la corrida NO falla (fallarla cada hora volvería ruido la
    notificación de GitHub), pero el canal roto queda dicho en el registro.
  - Si tiene que ser correo: relay interno de TI (lo correcto) o un servicio
    transaccional tipo Brevo/SMTP2GO, que validan remitente por correo y no por
    DNS. El código no necesita cambios: el envío ya lee servidor, puerto,
    usuario, clave y remitente de la configuración.
- [~] **Rutina viva, no tarea cerrada:** el repo es público, así que GitHub
  desactiva el workflow programado si pasa 60 días sin actividad, y la alerta
  dejaría de enviarse EN SILENCIO. Mitigación: editar `MANTENIMIENTO.md` cada 45
  días (una edición = actividad = reloj a cero). El instructivo y la bitácora
  están en ese archivo. Se decidió mantener el repo público a pedido del usuario;
  la alternativa definitiva era hacerlo privado (los privados están exentos de
  esa regla), a costa de consumir ~720 de los 2.000 minutos gratis de Actions.
- La lista de destinatarios NO va en el código (repo público): vive en el secret
  `ALERTA_DESTINATARIOS`. Si falta, `alertas.py` falla en vez de enviar a nadie
  en silencio.
- [ ] Pendiente técnico: `use_container_width` está deprecado en Streamlit
  (reemplazar por `width="stretch"` / `width="content"` en `app.py`).

## Archivos
`app.py` (UI: pestañas + filtros), `redash.py` (fuente de datos),
`analisis.py` (**cálculos y regla de alerta, sin Streamlit**: lo comparten el
dashboard y el correo), `termometro.py` (dashboard por hora, solo presentación),
`alertas.py` (correo de alerta), `ai_analyst.py` (text-to-SQL),
`llm.py` (Gemini/Claude), `data_source.py` (Excel de respaldo),
`autodiagnosticos.xlsx`, `conocimiento.md` (contexto de negocio que lee la IA,
editable por el usuario), `Abrir chatbot.bat` (lanzador para el usuario).
Regla: si se toca la lógica de "¿esta hora es rara?", se toca **solo en
`analisis.py`**, para que la pantalla y el correo no se desincronicen.
Nota: `README.md`, `chatbot.py`, `metrics.py` y `sample_data.py` son de la Fase 1
(prototipo con datos de ejemplo) y ya no los usa la app.
