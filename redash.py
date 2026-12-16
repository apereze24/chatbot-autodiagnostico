"""
Conector con Redash: trae el resultado de una consulta ya construida en Redash,
vía su API, y lo entrega como DataFrame para el chatbot.

Configuración (en .env local o en Secrets de Streamlit Cloud):
  REDASH_URL       = https://tu-redash.empresa.com   (sin / al final)
  REDASH_QUERY_ID  = 1234                              (el número de la consulta)
  REDASH_API_KEY   = tu_api_key_de_usuario            (NUNCA se comparte por chat)

Dos modos:
  - obtener_datos()            -> resultado ya cacheado en Redash (rápido).
  - obtener_datos(refrescar=True) -> corre la consulta de nuevo y espera (botón "Actualizar").
"""

import os
import time

import pandas as pd
import requests
from dotenv import load_dotenv

load_dotenv()


def _cfg():
    url = os.environ.get("REDASH_URL", "").rstrip("/")
    qid = os.environ.get("REDASH_QUERY_ID", "").strip()
    key = os.environ.get("REDASH_API_KEY", "").strip()
    return url, qid, key


def configurado() -> bool:
    url, qid, key = _cfg()
    return bool(url and qid and key)


def _headers(key: str) -> dict:
    return {"Authorization": f"Key {key}"}


# Columnas que son fechas pero llegan como texto: se convierten a fecha real
# para que el chatbot pueda agrupar por mes/año/semana y comparar sin errores.
_COLS_FECHA = [
    "started_at", "finished_at", "created_at",
    "ticket_create_date", "ticket_close_date",
]


def horas_a_local() -> float:
    """Horas que hay que sumarle a las fechas de Redash para dejarlas en hora local.

    Redash entrega las fechas en UTC. Colombia es UTC−5 (sin horario de verano),
    así que por defecto se les resta 5 horas. Sin este ajuste, "las 8 de la noche"
    aparecería como "la 1 de la mañana" y los picos por hora quedarían corridos.
    Si algún día la consulta de Redash empieza a devolver hora local, poner
    HORAS_UTC_A_LOCAL=0 en el .env / Secrets.
    """
    try:
        return float(os.environ.get("HORAS_UTC_A_LOCAL", "-5"))
    except ValueError:
        return -5.0


def _normalizar(df: pd.DataFrame) -> pd.DataFrame:
    """Convierte fechas a tipo fecha (en hora local) y agrega columnas numéricas."""
    if df.empty:
        return df
    # Las pruebas de carga no son clientes. Se quitan aquí, en el único punto por
    # donde pasan todos (chatbot, termómetro y alerta), para que ninguno cuente
    # algo que los otros no. El 30-oct-2026 una prueba de 500 corridas apareció
    # como "pico" de las 09:00 y habría sido una alerta falsa al equipo de CX.
    if "source" in df.columns:
        df = df[df["source"].fillna("").astype(str) != "load_test"].reset_index(drop=True)
    desfase = pd.Timedelta(hours=horas_a_local())
    for c in _COLS_FECHA:
        if c in df.columns:
            fechas = pd.to_datetime(df[c], errors="coerce")
            # Si vienen con zona horaria, la quitamos primero (ya normalizadas a UTC).
            if getattr(fechas.dtype, "tz", None) is not None:
                fechas = fechas.dt.tz_convert("UTC").dt.tz_localize(None)
            df[c] = fechas + desfase
    if "duration_seconds" in df.columns:
        df["duracion_min"] = (pd.to_numeric(df["duration_seconds"], errors="coerce") / 60).round(2)
    if "ticket_create_date" in df.columns and "ticket_close_date" in df.columns:
        df["ticket_resolucion_horas"] = (
            (df["ticket_close_date"] - df["ticket_create_date"]).dt.total_seconds() / 3600
        ).round(2)
    return df


def _a_dataframe(payload: dict, normalizar: bool = True) -> pd.DataFrame:
    data = payload["query_result"]["data"]
    columnas = [c["name"] for c in data["columns"]]
    df = pd.DataFrame(data["rows"])
    if not df.empty:
        orden = [c for c in columnas if c in df.columns]
        df = df[orden]
    return _normalizar(df) if normalizar else df


def _traer(qid: str, refrescar: bool, timeout_seg: int) -> pd.DataFrame:
    """Trae el resultado crudo (sin normalizar) de una consulta guardada."""
    url, _, key = _cfg()
    if not refrescar:
        r = requests.get(f"{url}/api/queries/{qid}/results.json",
                         headers=_headers(key), timeout=120)
        r.raise_for_status()
        return _a_dataframe(r.json(), normalizar=False)
    r = requests.post(f"{url}/api/queries/{qid}/refresh",
                      headers=_headers(key), timeout=60)
    r.raise_for_status()
    cuerpo = r.json()
    job_id = cuerpo.get("job", {}).get("id")
    if not job_id:
        return _a_dataframe(cuerpo, normalizar=False)
    return _esperar_resultado(url, key, job_id, timeout_seg, normalizar=False)


# --- Tickets de Redmine ------------------------------------------------------
# Los tickets ya no están en Odoo sino en Redmine, en otra base (Redshift). Se
# traen con su propia consulta guardada y se cruzan aquí, en Python.
def _qid_tickets() -> str:
    return os.environ.get("REDASH_QUERY_ID_TICKETS", "").strip() or "1288"


# Ventana para dar por "creado" un ticket AUT del mismo cliente cuando el
# autodiagnóstico no guardó el número: el ticket aparece ~1 minuto después.
# Migración de Odoo a Redmine: 3-sep-2026 (confirmado por negocio; en los datos,
# los casos sin ticket saltan de ~10 a ~40 diarios ese día). Hasta el 16-sep
# algunos todavía guardan número de Odoo: esos sí tuvieron ticket. UTC.
INICIO_REDMINE = pd.Timestamp("2026-09-03 05:00")
_TICKET_ANTES = pd.Timedelta(minutes=30)
_TICKET_DESPUES = pd.Timedelta(hours=24)

COLS_TICKET = ["ticket_ref", "ticket_name", "ticket_stage", "ticket_team", "ticket_type",
               "ticket_opening_reason", "ticket_close_reason",
               "ticket_create_date", "ticket_close_date"]


def _cruzar_tickets(runs: pd.DataFrame, tk: pd.DataFrame) -> pd.DataFrame:
    """Le pega a cada autodiagnóstico su ticket de Redmine, y marca los que dicen
    haber creado ticket pero no tienen ninguno (`ticket_verificacion`).

    Orden de búsqueda:
      1. `redmine_issue_id`: el ticket que el autodiagnóstico creó.
      2. `ticket_ref_contexto`: el ticket abierto por el que se bloqueó.
      3. Solo para final_outcome = TICKET_CREATED sin número: un ticket AUT del
         mismo cliente creado entre 30 min antes y 24 h después. Hace falta:
         en ~2 de cada 3 casos el ticket sí se crea pero el número no queda
         guardado en el autodiagnóstico (medido en dic-2026).
    """
    runs = runs.copy()
    for c in COLS_TICKET:
        runs[c] = None
    if tk.empty or runs.empty:
        runs["ticket_verificacion"] = None
        return runs

    tk = tk.copy()
    tk["ticket_create_date"] = pd.to_datetime(tk["ticket_create_date"], errors="coerce", format="ISO8601")
    tk["ticket_close_date"] = pd.to_datetime(tk["ticket_close_date"], errors="coerce", format="ISO8601")
    por_ref = tk.drop_duplicates("ticket_ref").set_index("ticket_ref")

    ref = pd.Series(None, index=runs.index, dtype=object)
    for col in ("redmine_issue_id", "ticket_ref_contexto"):
        if col in runs.columns:
            v = runs[col].where(runs[col].isin(por_ref.index))
            ref = ref.fillna(v)

    # 3) Respaldo por cliente y hora, solo para los TICKET_CREATED sin ticket.
    creado = pd.to_datetime(runs.get("created_at"), errors="coerce", format="ISO8601")
    if getattr(creado.dtype, "tz", None) is not None:
        creado = creado.dt.tz_convert("UTC").dt.tz_localize(None)
    pend = runs.index[(runs.get("final_outcome") == "TICKET_CREATED") & ref.isna()]
    if len(pend):
        aut = tk[tk["ticket_proyecto"] == "AUT"][
            ["ticket_ref", "ticket_create_date", "ticket_sysbrazo_id", "ticket_gaiia_id"]]
        cand = []
        for llave_run, llave_tk in (("client_id", "ticket_sysbrazo_id"), ("gaiia_id", "ticket_gaiia_id")):
            if llave_run not in runs.columns:
                continue
            p = pd.DataFrame({"idx": pend, "llave": runs.loc[pend, llave_run].astype(str),
                              "t": creado.loc[pend]})
            p = p[p["llave"].notna() & (p["llave"] != "None") & (p["llave"] != "")]
            a = aut.dropna(subset=[llave_tk]).assign(llave=lambda x: x[llave_tk].astype(str))
            cand.append(p.merge(a, on="llave"))
        if cand:
            m = pd.concat(cand, ignore_index=True)
            dif = m["ticket_create_date"] - m["t"]
            m = m[(dif >= -_TICKET_ANTES) & (dif <= _TICKET_DESPUES)]
            m = m.assign(d=dif.abs()).sort_values("d").drop_duplicates("idx")
            ref.loc[m["idx"].values] = m["ticket_ref"].values

    con = ref.notna()
    datos = por_ref.loc[ref[con].values]
    for c in COLS_TICKET:
        if c == "ticket_ref":
            runs.loc[con, c] = ref[con].values
        elif c in datos.columns:
            runs.loc[con, c] = datos[c].values

    # Verificación de los que dicen haber creado ticket. Si el autodiagnóstico es
    # más reciente que el último ticket que ya llegó a la copia de Redmine (que
    # va unas horas atrás), todavía no se puede afirmar que falte.
    corte = tk["ticket_create_date"].max()
    es_tc = runs.get("final_outcome") == "TICKET_CREATED"
    runs["ticket_verificacion"] = None
    runs.loc[es_tc & con, "ticket_verificacion"] = "Ticket creado"
    runs.loc[es_tc & ~con, "ticket_verificacion"] = "Sin ticket en Redmine"
    runs.loc[es_tc & ~con & (creado > corte), "ticket_verificacion"] = "Por confirmar"
    # Los tickets de Odoo no se pueden verificar aquí (ya no está conectado):
    # antes de la migración se asume que existen, y después solo si el
    # autodiagnóstico guardó su número.
    con_odoo = (runs["odoo_ticket_id"].notna() if "odoo_ticket_id" in runs.columns
                else pd.Series(False, index=runs.index))
    runs.loc[es_tc & ~con & ((creado < INICIO_REDMINE) | con_odoo), "ticket_verificacion"] = \
        "Ticket en Odoo (no verificable)"
    return runs


def obtener_datos(refrescar: bool = False, timeout_seg: int = 120,
                  con_tickets: bool = True) -> pd.DataFrame:
    """Autodiagnósticos (consulta REDASH_QUERY_ID), con su ticket de Redmine.

    `con_tickets=False` evita la segunda consulta (la alerta no la necesita)."""
    url, qid, key = _cfg()
    if not (url and qid and key):
        raise RuntimeError(
            "Falta configurar la conexión a Redash: REDASH_URL, REDASH_QUERY_ID y "
            "REDASH_API_KEY (en .env local o en Secrets de Streamlit)."
        )
    runs = _traer(qid, refrescar, max(timeout_seg, 180))
    if con_tickets and not runs.empty:
        try:
            tk = _traer(_qid_tickets(), refrescar, max(timeout_seg, 180))
        except Exception as e:  # sin tickets el chatbot sigue sirviendo para lo demás
            print(f"No pude traer los tickets de Redmine: {type(e).__name__}: {e}")
            tk = pd.DataFrame()
        runs = _cruzar_tickets(runs, tk)
        # Las llaves del cruce se quitan: redmine_issue_id falta en ~2/3 de los
        # casos aunque el ticket exista, y la IA lo usaba para contar el "limbo"
        # (respondía ~700 en vez de ~145). ticket_ref y ticket_verificacion ya
        # dicen lo correcto.
        runs = runs.drop(columns=["redmine_issue_id", "ticket_ref_contexto", "odoo_ticket_id"],
                         errors="ignore")
    return _normalizar(runs)


def _esperar_resultado(url: str, key: str, job_id: str, timeout_seg: int,
                       pausa: float = 2, normalizar: bool = True) -> pd.DataFrame:
    """Espera a que Redash termine de correr una consulta y trae el resultado."""
    esperado = 0.0
    while esperado < timeout_seg:
        time.sleep(pausa)
        esperado += pausa
        jr = requests.get(f"{url}/api/jobs/{job_id}", headers=_headers(key), timeout=60)
        jr.raise_for_status()
        j = jr.json().get("job", {})
        estado = j.get("status")
        if estado == 3:  # éxito
            result_id = j.get("query_result_id")
            rr = requests.get(
                f"{url}/api/query_results/{result_id}.json",
                headers=_headers(key), timeout=120,
            )
            rr.raise_for_status()
            return _a_dataframe(rr.json(), normalizar=normalizar)
        if estado == 4:  # error
            raise RuntimeError(f"La consulta falló en Redash: {j.get('error')}")

    raise RuntimeError("La actualización tardó demasiado. Intenta de nuevo en un momento.")


def consultar_sql(sql: str, data_source_id: int, timeout_seg: int = 120) -> pd.DataFrame:
    """Corre una consulta SQL directa (no una consulta guardada) en una fuente de Redash.

    La usa la alerta para leer las tablas en vivo. La consulta guardada que
    alimenta el chatbot lee una vista materializada que se refresca cada cierto
    tiempo (se midió ~30 min de atraso), y con eso no se puede avisar de un pico
    a los pocos minutos. Requiere que la API key sea de un usuario con permiso
    para correr consultas en esa fuente, no la key de una consulta puntual."""
    url, _, key = _cfg()
    if not (url and key):
        raise RuntimeError("Falta configurar REDASH_URL y REDASH_API_KEY.")
    r = requests.post(
        f"{url}/api/query_results", headers=_headers(key), timeout=60,
        json={"query": sql, "data_source_id": int(data_source_id), "max_age": 0},
    )
    r.raise_for_status()
    cuerpo = r.json()
    if "query_result" in cuerpo:
        return _a_dataframe(cuerpo)
    return _esperar_resultado(url, key, cuerpo["job"]["id"], timeout_seg, pausa=1)
